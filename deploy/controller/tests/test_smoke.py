from io import BytesIO

from deploy.controller.smoke import decode_response


def test_smoke_accepts_nginx_html_denial_as_well_as_api_json():
    assert decode_response(BytesIO(b'{"detail":"not found"}')) == {"detail": "not found"}
    assert decode_response(BytesIO(b"<html>403 Forbidden</html>")) == "<html>403 Forbidden</html>"
