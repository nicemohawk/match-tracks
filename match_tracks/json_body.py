"""The JSON object a route reads its named parameters from."""

from flask import abort, jsonify, make_response, request


def json_object():
    """The request's JSON body as a dict.

    A missing, malformed or ``null`` body is ``{}``, so the route answers its
    own missing-parameter 400. A well-formed body that is not an object (a list,
    string, number or boolean) ends the request with
    ``400 {"reason": "invalid_json_body"}``.
    """
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        abort(make_response(jsonify({'reason': 'invalid_json_body'}), 400))
    return body
