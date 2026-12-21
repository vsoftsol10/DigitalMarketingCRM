from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from django.test import SimpleTestCase

from .media_storage.http_range import R2RangeProbeProxy


SIGNED_URL = "https://account.r2.cloudflarestorage.com/bucket/key?signature=never-log"


class R2RangeProbeProxyTests(SimpleTestCase):
    databases = set()

    @staticmethod
    def _upstream_for_range(range_header, object_size):
        bounds = range_header.removeprefix("bytes=").split("-")
        start = int(bounds[0])
        end = min(int(bounds[1]), object_size - 1)
        length = end - start + 1
        response = SimpleNamespace(
            status_code=206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{object_size}",
                "Content-Length": str(length),
                "Content-Type": "video/mp4",
            },
            iter_content=Mock(return_value=iter([b"x" * length])),
            close=Mock(),
        )
        return response

    @staticmethod
    def _request(proxy, *, range_header=None):
        parsed = urlsplit(proxy.url)
        connection = HTTPConnection(parsed.hostname, parsed.port, timeout=5)
        headers = {"Range": range_header} if range_header else {}
        connection.request("GET", parsed.path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        result = response.status, response.getheaders(), body
        connection.close()
        return result

    @patch("apps.common.media_storage.http_range.requests.get")
    def test_open_ended_range_is_clipped_and_byte_counted(self, get):
        object_size = 20
        get.side_effect = lambda _url, headers, **_kwargs: self._upstream_for_range(
            headers["Range"], object_size
        )
        with patch(
            "apps.common.media_storage.http_range.RANGE_RESPONSE_CHUNK_BYTES", 4
        ), patch(
            "apps.common.media_storage.http_range.RANGE_TOTAL_BUDGET_BYTES", 12
        ):
            with R2RangeProbeProxy(
                signed_url=SIGNED_URL,
                object_size=object_size,
                content_type="video/mp4",
            ) as proxy:
                status, headers, body = self._request(
                    proxy,
                    range_header="bytes=0-",
                )
                header_map = {name.lower(): value for name, value in headers}

        self.assertEqual(status, 206)
        self.assertEqual(len(body), 4)
        self.assertEqual(header_map["content-range"], "bytes 0-3/20")
        self.assertEqual(proxy.stats["range_requests"], 1)
        self.assertEqual(proxy.stats["bytes_retrieved"], 4)
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["headers"], {"Range": "bytes=0-3"})
        self.assertNotIn("signature=", proxy.url)

    @patch("apps.common.media_storage.http_range.requests.get")
    def test_range_budget_is_enforced_across_multiple_requests(self, get):
        object_size = 20
        get.side_effect = lambda _url, headers, **_kwargs: self._upstream_for_range(
            headers["Range"], object_size
        )
        with patch(
            "apps.common.media_storage.http_range.RANGE_RESPONSE_CHUNK_BYTES", 4
        ), patch(
            "apps.common.media_storage.http_range.RANGE_TOTAL_BUDGET_BYTES", 6
        ):
            with R2RangeProbeProxy(
                signed_url=SIGNED_URL,
                object_size=object_size,
                content_type="video/mp4",
            ) as proxy:
                self.assertEqual(self._request(proxy, range_header="bytes=0-")[0], 206)
                self.assertEqual(self._request(proxy, range_header="bytes=4-")[0], 206)
                final_status, _, final_body = self._request(
                    proxy,
                    range_header="bytes=6-",
                )

        self.assertEqual(final_status, 413)
        self.assertEqual(final_body, b"")
        self.assertEqual(proxy.stats["bytes_retrieved"], 6)
        self.assertEqual(proxy.failure_code, "range_budget_exceeded")
        self.assertEqual(get.call_count, 2)

    @patch("apps.common.media_storage.http_range.requests.get")
    def test_upstream_ignoring_range_is_refused_without_reading_full_body(self, get):
        full_response = SimpleNamespace(
            status_code=200,
            headers={"Content-Length": "20"},
            iter_content=Mock(return_value=iter([b"x" * 20])),
            close=Mock(),
        )
        get.return_value = full_response
        with R2RangeProbeProxy(
            signed_url=SIGNED_URL,
            object_size=20,
            content_type="video/mp4",
        ) as proxy:
            status, _, body = self._request(proxy, range_header="bytes=0-")

        self.assertEqual(status, 502)
        self.assertEqual(body, b"")
        full_response.iter_content.assert_not_called()
        self.assertEqual(proxy.failure_code, "range_not_supported")
        self.assertEqual(proxy.stats["bytes_retrieved"], 0)

    @patch("apps.common.media_storage.http_range.requests.get")
    def test_unranged_request_is_rejected(self, get):
        with R2RangeProbeProxy(
            signed_url=SIGNED_URL,
            object_size=20,
            content_type="video/mp4",
        ) as proxy:
            status, _, body = self._request(proxy)

        self.assertEqual(status, 416)
        self.assertEqual(body, b"")
        get.assert_not_called()
        self.assertEqual(proxy.failure_code, "range_not_supported")
