from io import BytesIO
from unittest.mock import patch

import requests
from django.test import SimpleTestCase
from urllib3._collections import HTTPHeaderDict
from urllib3.connection import body_to_chunks
from urllib3.response import HTTPResponse

from apps.integrations.meta.client import MetaAPIClient
from apps.integrations.meta.exceptions import MetaAPIError


class _CapturingConnectionPool:
    def __init__(self):
        self.headers = None
        self.chunked = None
        self.body_type = None
        self.chunks = []

    def urlopen(self, method, url, body, headers, chunked, **kwargs):
        self.headers = dict(headers)
        self.chunked = chunked
        self.body_type = type(body)
        self.chunks = list(
            body_to_chunks(body, method, blocksize=64 * 1024).chunks or ()
        )
        return HTTPResponse(
            body=BytesIO(b'{"id":"facebook-photo-id"}'),
            headers=HTTPHeaderDict({"Content-Type": "application/json"}),
            status=200,
            preload_content=False,
            reason="OK",
        )


class FacebookMultipartPhotoUploadTests(SimpleTestCase):
    def test_multipart_photo_upload_streams_one_content_length_framed_body(self):
        image_bytes = bytes(index % 251 for index in range(300_000))
        image_file = BytesIO(image_bytes)
        image_file.seek(len(image_bytes))
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter()
        pool = _CapturingConnectionPool()
        session.mount("https://", adapter)

        def post_through_mock_adapter(url, *, data, headers, timeout):
            return session.post(
                url,
                data=data,
                headers=headers,
                timeout=timeout,
            )

        client = MetaAPIClient()
        try:
            with (
                patch.object(
                    adapter,
                    "get_connection_with_tls_context",
                    return_value=pool,
                ),
                patch.object(adapter, "cert_verify", return_value=None),
                patch(
                    "apps.integrations.meta.client.requests.post",
                    side_effect=post_through_mock_adapter,
                ) as post,
            ):
                result = client.upload_page_photo(
                    "page-123",
                    access_token="page-token-test-only",
                    caption="multipart caption",
                    image_file=image_file,
                    file_size=len(image_bytes),
                )
        finally:
            session.close()

        request_body = b"".join(pool.chunks)
        self.assertEqual(result, {"id": "facebook-photo-id"})
        self.assertEqual(client.last_response_status_code, 200)
        self.assertEqual(post.call_args.args[0], f"{client.base_url}/page-123/photos")
        self.assertEqual(
            int(pool.headers["Content-Length"]),
            len(request_body),
        )
        self.assertNotIn("Transfer-Encoding", pool.headers)
        self.assertFalse(pool.chunked)
        self.assertNotIn(pool.body_type, (bytes, bytearray))
        self.assertIn(b'name="caption"\r\n\r\nmultipart caption', request_body)
        self.assertIn(b'name="access_token"\r\n\r\npage-token-test-only', request_body)
        self.assertIn(b'name="source"; filename="facebook-optimized.jpg"', request_body)
        self.assertIn(b"Content-Type: image/jpeg", request_body)
        self.assertIn(image_bytes, request_body)
        self.assertTrue(pool.chunks)
        self.assertLessEqual(max(map(len, pool.chunks)), 64 * 1024)

    @patch("apps.integrations.meta.client.requests.post")
    def test_meta_error_payload_is_preserved(self, post):
        response = requests.Response()
        response.status_code = 400
        response._content = (
            b'{"error":{"message":"Invalid image","code":100,'
            b'"error_subcode":123,"fbtrace_id":"safe-trace"}}'
        )
        post.return_value = response

        with self.assertRaises(MetaAPIError) as raised:
            MetaAPIClient().upload_page_photo(
                "page-123",
                access_token="page-token-test-only",
                caption="caption",
                image_file=BytesIO(b"jpeg"),
                file_size=4,
            )

        self.assertEqual(
            raised.exception.error_payload["error"]["error_subcode"],
            123,
        )
        self.assertEqual(
            raised.exception.error_payload["error"]["fbtrace_id"],
            "safe-trace",
        )

    @patch("apps.integrations.meta.client.requests.post")
    def test_unpublished_upload_omits_caption_and_streams_published_false(self, post):
        captured = {}
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"id":"unpublished-photo-id"}'

        def capture_request(url, *, data, headers, timeout):
            captured["url"] = url
            captured["headers"] = headers
            captured["timeout"] = timeout
            chunks = []
            while True:
                chunk = data.read(32 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            captured["body"] = b"".join(chunks)
            return response

        post.side_effect = capture_request
        image = BytesIO(b"optimized-jpeg-content")
        result = MetaAPIClient().upload_page_photo(
            "page-123",
            access_token="page-token-test-only",
            caption=None,
            image_file=image,
            file_size=len(b"optimized-jpeg-content"),
            published=False,
        )

        self.assertEqual(result, {"id": "unpublished-photo-id"})
        self.assertIn(b'name="published"\r\n\r\nfalse', captured["body"])
        self.assertNotIn(b'name="caption"', captured["body"])
        self.assertIn(b'name="access_token"', captured["body"])
        self.assertEqual(
            int(captured["headers"]["Content-Length"]),
            len(captured["body"]),
        )
        self.assertNotIn("Transfer-Encoding", captured["headers"])
        self.assertTrue(captured["timeout"])

    @patch("apps.integrations.meta.client.requests.post")
    def test_transport_failure_is_not_retried_and_does_not_expose_token(self, post):
        post.side_effect = requests.Timeout("private transport detail")

        with self.assertLogs(
            "apps.integrations.meta.client",
            level="WARNING",
        ) as logs:
            with self.assertRaises(MetaAPIError):
                MetaAPIClient().upload_page_photo(
                    "page-123",
                    access_token="page-token-secret-test",
                    caption="caption",
                    image_file=BytesIO(b"jpeg"),
                    file_size=4,
                )

        post.assert_called_once()
        output = "\n".join(logs.output)
        self.assertNotIn("page-token-secret-test", output)
        self.assertNotIn("private transport detail", output)
