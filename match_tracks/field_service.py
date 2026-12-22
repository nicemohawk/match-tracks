"""Community field database: merging field observations into canonical fields.

Devices upload two kinds of field outline, as raw ``[[lat, lon], ...]`` points:

* trained: a player walked the perimeter (high-quality geometry), and
* detected: the app worked the field out itself, usually as the four corners of
  a rectangle (lower-quality; stored as an inferred field).

Both are stored as the field's ``outline``, but walked geometry outranks
detected geometry: a detected outline never moves or replaces a walked one, and
the first walked outline replaces a detected one. Match GPS tracks are never
used as field evidence: a match upload only links the match to a known field.

Each observation is fit to an oriented rectangle (``geometry.FittedRect``) and
either merged into an existing canonical :class:`~match_tracks.models.CommunityField`
row describing the same physical pitch, or stored as a brand-new canonical row.
When two uploads turn out to describe the same field, the loser becomes an
"alias stub" whose ``merged_into`` points at the surviving canonical uuid, so
that later references by the original field_uuid still resolve.

Confidence formula
------------------
A field's confidence starts from a base that reflects the best evidence seen so
far (``CONFIDENCE_BASE_TRAINED`` if any trained observation contributed,
otherwise ``CONFIDENCE_BASE_INFERRED``) and climbs toward 1.0 as independent
observations accumulate:

    confidence = 1 - (1 - base) * CONFIDENCE_DECAY ** (observation_count - 1)

The remaining gap to 1.0 shrinks by a constant factor (``CONFIDENCE_DECAY``)
with every extra observation, so confidence is monotonically increasing in the
observation count and asymptotically approaches — but never reaches — 1.0.
"""

from typing import Optional, Sequence

from mongoengine import NotUniqueError
from mongoengine.errors import SaveConditionError

from match_tracks import geometry, sports_config
from match_tracks.geometry import FittedRect
from match_tracks.models import CommunityField

# Confidence bases: trained outlines are trusted more than detected ones.
CONFIDENCE_BASE_TRAINED = 0.7
CONFIDENCE_BASE_INFERRED = 0.3
# Per-observation shrink factor of the remaining gap to full confidence.
CONFIDENCE_DECAY = 0.85

# Bounding-box prefilter half-width in degrees (~200 m) before the exact
# geometry predicate decides whether two rectangles are the same field.
CENTER_BOUNDING_BOX_DEGREES = 0.002

# How many merged uploads a field remembers, so that a retry never counts twice.
MERGED_UPLOADS_REMEMBERED = 200

# How often an upload is tried while others keep changing the same field.
INGEST_ATTEMPTS = 10


class FieldUploadRefused(ValueError):
    """An outline that can't be stored under its uuid; ``reason`` goes on the wire."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def compute_confidence(base: float, observation_count: int) -> float:
    """Confidence for a field seen ``observation_count`` times from ``base``.

    ``1 - (1 - base) * CONFIDENCE_DECAY ** (observation_count - 1)``. With one
    observation the result equals ``base``; each additional observation shrinks
    the gap to 1.0 by ``CONFIDENCE_DECAY``, so the value strictly increases in
    ``observation_count`` and approaches (never reaches) 1.0.
    """
    return 1.0 - (1.0 - base) * CONFIDENCE_DECAY ** (observation_count - 1)


def resolve_field_uuid(field_uuid: Optional[str]) -> Optional[CommunityField]:
    """Return the canonical CommunityField for ``field_uuid``, or ``None``.

    Lowercases the uuid, loads the row, and follows ``merged_into`` alias
    pointers to the surviving canonical row. A ``visited`` set guards against a
    cycle of alias pointers.
    """
    if not field_uuid:
        return None
    current_uuid = field_uuid.lower()
    visited = set()
    while current_uuid and current_uuid not in visited:
        visited.add(current_uuid)
        field = CommunityField.objects(uuid=current_uuid).first()
        if field is None:
            return None
        if field.merged_into is None:
            return field
        current_uuid = field.merged_into.lower()
    return None


def find_matching_canonical_field(rect: FittedRect,
                                  sport_id: Optional[str] = None) -> Optional[CommunityField]:
    """Find the canonical field describing the same physical pitch as ``rect``.

    Prefilters canonical rows (``merged_into=None``) by a small bounding box
    around the rectangle center, then applies ``geometry.rects_match_same_field``.
    Fields only match within the same sport (None ≡ soccer). If several rows
    match, returns the one whose center is nearest by haversine distance.
    """
    candidates = CommunityField.objects(
        merged_into=None,
        rect_center_lat__gte=rect.center_lat - CENTER_BOUNDING_BOX_DEGREES,
        rect_center_lat__lte=rect.center_lat + CENTER_BOUNDING_BOX_DEGREES,
        rect_center_lon__gte=rect.center_lon - CENTER_BOUNDING_BOX_DEGREES,
        rect_center_lon__lte=rect.center_lon + CENTER_BOUNDING_BOX_DEGREES,
    )

    best_field = None
    best_distance = None
    for candidate in candidates:
        if not sports_config.sports_match(candidate.sport_id, sport_id):
            continue
        candidate_rect = _rect_from_field(candidate)
        if not geometry.rects_match_same_field(candidate_rect, rect):
            continue
        distance = geometry.haversine_distance_m(
            candidate.rect_center_lat, candidate.rect_center_lon,
            rect.center_lat, rect.center_lon,
        )
        if best_distance is None or distance < best_distance:
            best_field = candidate
            best_distance = distance
    return best_field


def merge_observation_into_field(canonical: CommunityField, rect: FittedRect, *,
                                 outline: Optional[Sequence] = None,
                                 device_id: Optional[str] = None,
                                 observed_trained: bool = False,
                                 upload_uuid: Optional[str] = None) -> CommunityField:
    """Fold a new observation into ``canonical`` and persist it.

    Center lat/lon, length, and width are updated as an incremental weighted
    average with weights ``(count, 1)``, so a new observation moves each toward
    its value by ``1 / (count + 1)`` of the delta. ``count`` is the observations
    of the same kind so far: on a trained field only the trained ones, so
    detected uploads never dilute a later walk.
    Heading uses ``geometry.average_headings_deg`` (wrap-correct). A richer
    outline replaces a poorer one. Walked geometry outranks detected geometry:
    the first trained observation replaces the rectangle and outline outright,
    and an untrained one leaves those of a trained field alone. Contributing
    devices, trained-evidence flag, source, confidence, and observation count
    are updated per the merge rules.

    Raises ``SaveConditionError``, changing nothing, if the stored count is no
    longer the one read: another merge got in between, and this write would drop
    its contributor. With ``upload_uuid``, the same write records that upload as
    merged, and also refuses one that already was.
    """
    existing_count = canonical.observation_count or 0
    trained_count = 0
    if canonical.has_trained_observation:
        trained_count = canonical.trained_observation_count
        if trained_count is None:  # stored before trained observations were counted
            trained_count = existing_count

    if observed_trained or not canonical.has_trained_observation:
        first_trained = observed_trained and not canonical.has_trained_observation
        geometry_weight = trained_count if observed_trained else existing_count
        canonical.rect_center_lat = _weighted_average(
            canonical.rect_center_lat, geometry_weight, rect.center_lat)
        canonical.rect_center_lon = _weighted_average(
            canonical.rect_center_lon, geometry_weight, rect.center_lon)
        canonical.rect_length_m = _weighted_average(
            canonical.rect_length_m, geometry_weight, rect.length_m)
        canonical.rect_width_m = _weighted_average(
            canonical.rect_width_m, geometry_weight, rect.width_m)
        canonical.rect_heading_deg = geometry.average_headings_deg(
            canonical.rect_heading_deg, geometry_weight, rect.heading_deg, 1)

        # Outline: of the same kind, keep whichever has the most perimeter points.
        if outline is not None and (
                first_trained or len(outline) > len(canonical.outline or [])):
            canonical.outline = list(outline)

    canonical.observation_count = existing_count + 1
    canonical.trained_observation_count = trained_count + (1 if observed_trained else 0)

    if device_id is not None and device_id not in canonical.contributing_device_ids:
        canonical.contributing_device_ids.append(device_id)

    canonical.has_trained_observation = canonical.has_trained_observation or observed_trained
    # A real observation confirms a satellite-seeded field.
    canonical.seeded = False

    # Source upgrade: multiple contributors make it community-sourced;
    # otherwise a trained observation beats an inferred-only field.
    if len(set(canonical.contributing_device_ids)) > 1:
        canonical.source = 'community'
    elif canonical.has_trained_observation:
        canonical.source = 'trained'
    else:
        canonical.source = 'inferred'

    confidence_base = (CONFIDENCE_BASE_TRAINED if canonical.has_trained_observation
                       else CONFIDENCE_BASE_INFERRED)
    canonical.confidence = compute_confidence(confidence_base, canonical.observation_count)

    save_condition = {'observation_count': existing_count}
    if upload_uuid is not None:
        canonical.merged_upload_uuids = [
            *canonical.merged_upload_uuids, upload_uuid][-MERGED_UPLOADS_REMEMBERED:]
        save_condition['merged_upload_uuids__ne'] = upload_uuid
    canonical.save(save_condition=save_condition)
    return canonical


def ingest_trained_field(device_id: str, field_uuid: str,
                         outline_coordinates: Sequence[Sequence[float]],
                         name: Optional[str] = None,
                         sport_id: Optional[str] = None,
                         detected: bool = False) -> Optional[CommunityField]:
    """Ingest a device-uploaded field outline: walked, or ``detected`` by the app.

    Idempotent on ``field_uuid``: if the uuid already resolves (canonical or
    alias), returns the canonical without bumping counts (client retry safety).
    The exception is a device walking a field that only it has contributed to
    and that nobody has walked: that upgrades the field, or raises
    ``FieldUploadRefused`` when the walk is somewhere else (``_walk_upgrades``).
    Otherwise fits a rectangle to the outline (returning ``None`` on a
    degenerate outline — caller treats this as non-fatal). A matching canonical
    field of the same sport absorbs the observation and an alias stub is
    created for the incoming uuid; with no match a new canonical field is stored.

    Rows are strict inserts, so of two simultaneous posts of one new uuid the
    first to insert wins and the other is handled as a retry of it. A post that
    merges stores its alias stub first; if it dies before the merge, a retry
    does the merge, and never twice (``merged_upload_uuids``).
    ``FieldUploadRefused('uuid_taken')`` when the row holding the uuid leads to
    no field, ``'field_busy'`` when others kept changing the field meanwhile; a
    later retry of the same uuid then finishes the upload.
    """
    for _attempt in range(INGEST_ATTEMPTS):
        try:
            return _ingest_outline(device_id, field_uuid.lower(), outline_coordinates, name,
                                   sport_id, detected)
        except (NotUniqueError, SaveConditionError):
            continue  # another post got in between: look again
    raise FieldUploadRefused(
        'uuid_taken' if resolve_field_uuid(field_uuid) is None else 'field_busy')


def _ingest_outline(device_id, normalized_uuid, outline_coordinates, name, sport_id, detected):
    """One attempt at ``ingest_trained_field``. ``NotUniqueError``, with nothing
    changed, when another post stored the uuid since it was looked up;
    ``SaveConditionError`` when another changed the field since it was read, which
    leaves at most this upload's stub, marked ``merge_pending`` for the next attempt."""
    normalized_sport = sports_config.normalized_sport_id(sport_id)

    existing = resolve_field_uuid(normalized_uuid)
    # An alias stub whose merge never finished: this retry completes it (S33-6).
    merge_pending = (existing is not None and existing.uuid != normalized_uuid
                     and CommunityField.objects(uuid=normalized_uuid, device_id=device_id,
                                                merge_pending=True).first() is not None)
    if existing is not None and not merge_pending and (
            detected or existing.has_trained_observation
            or existing.contributing_device_ids != [device_id]):
        return existing

    rect = geometry.fit_rect_to_coordinates(outline_coordinates)
    if rect is None:
        return None
    if existing is not None and not _walk_upgrades(existing, rect):
        raise FieldUploadRefused('different_field')

    if existing is None:
        # Earlier builds could alias a row to itself in the race above, losing
        # the outline; the device's re-upload replaces it.
        CommunityField.objects(uuid=normalized_uuid, merged_into=normalized_uuid,
                               device_id=device_id).delete()

    canonical = existing or find_matching_canonical_field(rect, sport_id=normalized_sport)
    if canonical is not None:
        if existing is None:
            # Alias stub so later references by the incoming uuid resolve. Stored
            # before the merge: a lost insert must not count the outline.
            CommunityField(
                uuid=normalized_uuid,
                device_id=device_id,
                name=name,
                merged_into=canonical.uuid,
                merge_pending=True,
            ).save(force_insert=True)
            merge_pending = True
        if not merge_pending or normalized_uuid not in canonical.merged_upload_uuids:
            merge_observation_into_field(
                canonical, rect,
                outline=outline_coordinates,
                device_id=device_id,
                observed_trained=not detected,
                upload_uuid=normalized_uuid if merge_pending else None,
            )
        if merge_pending:
            CommunityField.objects(uuid=normalized_uuid).update_one(unset__merge_pending=True)
        return canonical

    new_field = CommunityField(
        uuid=normalized_uuid,
        device_id=device_id,
        name=name,
        outline=list(outline_coordinates),
        rect_center_lat=rect.center_lat,
        rect_center_lon=rect.center_lon,
        rect_length_m=rect.length_m,
        rect_width_m=rect.width_m,
        rect_heading_deg=rect.heading_deg,
        source='inferred' if detected else 'trained',
        observation_count=1,
        confidence=CONFIDENCE_BASE_INFERRED if detected else CONFIDENCE_BASE_TRAINED,
        has_trained_observation=not detected,
        trained_observation_count=0 if detected else 1,
        contributing_device_ids=[device_id],
        sport_id=normalized_sport,
    )
    new_field.save(force_insert=True)
    return new_field


def _walk_upgrades(existing: CommunityField, rect: FittedRect) -> bool:
    """True when a walk sent under ``existing``'s own uuid may replace its geometry.

    A detected rectangle can be badly wrong in size or heading (half a pitch,
    say), and correcting it is what the walk is for, so only the place must
    agree: the centers are within the same-field distance. A pitch found in
    imagery is shown to everyone, so its walk must pass the full same-field
    test, as it would under a new uuid.
    """
    existing_rect = _rect_from_field(existing)
    if existing.seeded_origin:
        return geometry.rects_match_same_field(existing_rect, rect)
    return geometry.haversine_distance_m(
        existing_rect.center_lat, existing_rect.center_lon, rect.center_lat, rect.center_lon,
    ) < geometry.SAME_FIELD_CENTER_DISTANCE_M


def _weighted_average(existing_value: float, existing_count: int, new_value: float) -> float:
    """Incremental weighted mean: ``(existing * count + new) / (count + 1)``."""
    return (existing_value * existing_count + new_value) / (existing_count + 1)


def _rect_from_field(field: CommunityField) -> FittedRect:
    """Reconstruct a :class:`FittedRect` from a stored CommunityField row."""
    return FittedRect(
        center_lat=field.rect_center_lat,
        center_lon=field.rect_center_lon,
        length_m=field.rect_length_m,
        width_m=field.rect_width_m,
        heading_deg=field.rect_heading_deg,
    )
