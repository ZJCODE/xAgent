"""Offline tests for bounded public web reading."""

import asyncio
import gzip
import socket
import unittest
from unittest.mock import patch

import httpx

from xagent.tools import web_fetch_tool as web
from xagent.core.context.budget import estimate


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False
        self.count = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.count += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class WebFetchTests(unittest.IsolatedAsyncioTestCase):
    url = "https://example.com/path"

    async def asyncSetUp(self):
        self.tool = web.create_web_fetch_tool()
        self.requests = []
        self.response = lambda request: httpx.Response(200, text="Hello world.")
        client = httpx.AsyncClient

        async def handler(request):
            self.requests.append(request)
            response = self.response(request)
            return await response if asyncio.iscoroutine(response) else response

        def factory(**kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            self.assertFalse(kwargs["trust_env"])
            self.assertEqual(kwargs["limits"].max_keepalive_connections, 0)
            return client(transport=httpx.MockTransport(handler), **kwargs)

        self.enter_patch(patch.object(web.httpx, "AsyncClient", factory))
        self.dns = self.enter_patch(patch.object(asyncio.get_running_loop(), "getaddrinfo"))
        self.dns.return_value = self.addresses("1.1.1.1")

    def enter_patch(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    @staticmethod
    def addresses(*ips):
        return [(None, None, None, "", (ip, 443)) for ip in ips]

    def test_schema(self):
        spec = self.tool.tool_spec["function"]
        self.assertEqual(spec["name"], "web_fetch")
        self.assertEqual(spec["parameters"]["required"], ["url"])
        self.assertEqual(set(spec["parameters"]["properties"]), {"url", "offset"})

    async def test_single_parse_html(self):
        html = "<html><head><title>Test Page</title></head><body><p>Hello world.</p></body></html>"
        self.response = lambda _: httpx.Response(200, html=html)
        with patch.object(web, "load_html", wraps=web.load_html) as parse:
            result = await self.tool("  " + self.url + "#intro ")
        self.assertEqual(result, {"url": self.url, "title": "Test Page", "content": "Hello world."})
        parse.assert_called_once()
        req = self.requests[0]
        self.assertEqual(req.url.host, "1.1.1.1")
        self.assertEqual(req.headers["host"], "example.com")
        self.assertEqual(req.extensions["sni_hostname"], "example.com")
        self.assertEqual(req.extensions["timeout"]["connect"], 4)
        self.assertEqual(req.extensions["timeout"]["read"], 8)

    async def test_non_html(self):
        with patch.object(web.trafilatura, "extract", side_effect=AssertionError):
            for mime in ("text/plain", "text/markdown", "application/json", "application/ld+json"):
                self.response = lambda _: httpx.Response(
                    200, content=b'{"name":"caf\xe9"}', headers={"content-type": mime + "; charset=latin1"})
                result = await self.tool(self.url + "?type=" + mime)
                self.assertEqual(result["content"], '{"name":"café"}')

    async def test_invalid_inputs(self):
        for url in ("", " ", None, "file:///etc", "javascript:alert(1)", "https:///path",
                    "https://user:password@example.com", "https://example.com/" + "a" * 8200):
            self.assertEqual((await self.tool(url))["status"], "error")
        for offset in (-1, 0.5, True, "0"):
            self.assertEqual((await self.tool(self.url, offset))["status"], "error")
        self.assertFalse(self.requests)

    async def test_private_and_mixed_dns_blocked(self):
        for ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.0.1", "169.254.1.1",
                   "0.0.0.0", "::1", "fe80::1", "::ffff:127.0.0.1", "224.0.0.1"):
            self.dns.return_value = self.addresses("1.1.1.1", ip)
            self.assertIn("public", (await self.tool(self.url))["message"])
        self.assertFalse(self.requests)

    async def test_dns_failure(self):
        self.dns.side_effect = socket.gaierror()
        self.assertEqual((await self.tool(self.url))["status"], "error")
        self.assertFalse(self.requests)

    async def test_redirect_revalidates(self):
        self.response = lambda _: httpx.Response(302, headers={"location": "http://internal.test/"})
        self.dns.side_effect = [self.addresses("1.1.1.1"), self.addresses("127.0.0.1")]
        self.assertIn("public", (await self.tool(self.url))["message"])
        self.assertEqual(len(self.requests), 1)

    async def test_redirect_on_shared_ip_changes_identity_and_drops_cookies(self):
        responses = iter([httpx.Response(302, headers={
            "location": "https://other.example.com/news", "set-cookie": "session=test",
        }), httpx.Response(200, text="news"), httpx.Response(200, text="updated")])
        self.response = lambda _: next(responses)
        page = await self.tool(self.url)
        self.assertEqual(page["url"], "https://other.example.com/news")
        redirected = self.requests[1]
        self.assertEqual(redirected.extensions["sni_hostname"], "other.example.com")
        self.assertEqual(redirected.headers["host"], "other.example.com")
        self.assertNotIn("cookie", redirected.headers)
        self.assertEqual((await self.tool(self.url))["content"], "updated")

    async def test_redirect_limit(self):
        self.response = lambda _: httpx.Response(302, headers={"location": "/again"})
        self.assertIn("redirects", (await self.tool(self.url))["message"])
        self.assertEqual(len(self.requests), 4)

    async def test_final_url_and_continuation(self):
        text = "长" * 3500 + "\n\n" + "word 🍎 " * 3500 + "end"
        responses = iter([httpx.Response(302, headers={"location": "/article"}),
                          httpx.Response(200, text=text)])
        self.response = lambda _: next(responses)
        page = await self.tool(self.url)
        self.assertEqual(page["url"], "https://example.com/article")
        self.assertEqual(page["next_offset"], 3502)
        result = page["content"]
        while "next_offset" in page:
            self.assertEqual(page["next_offset"], len(result))
            page = await self.tool(page["url"], page["next_offset"])
            self.assertLessEqual(estimate(page["content"]), 4000)
            result += page["content"]
        self.assertEqual(result, text)
        self.assertEqual(len(self.requests), 2)
        self.assertIn("Offset", (await self.tool(self.url, len(text)))["message"])

    async def test_early_stop_before_download(self):
        for headers in ({"content-length": str(web._MAX_BODY + 1)}, {"content-type": "image/jpeg"},
                        {"content-type": "application/zip"}, {"content-type": "video/mp4"}):
            stream = Stream([b"ignored"])
            self.response = lambda _: httpx.Response(200, headers=headers, stream=stream)
            self.assertEqual((await self.tool(self.url))["status"], "error")
            self.assertTrue(stream.closed)
            self.assertEqual(stream.count, 0)

    async def test_stream_limits_without_length(self):
        with patch.object(web, "_MAX_BODY", 100):
            for headers, chunks in [({}, [b"a" * 70, b"b" * 31]),
                                    ({"content-encoding": "gzip"}, [gzip.compress(b"a" * 101)])]:
                stream = Stream(chunks + [b"unread"])
                self.response = lambda _: httpx.Response(200, headers=headers, stream=stream)
                self.assertIn("exceeds", (await self.tool(self.url))["message"])
                self.assertTrue(stream.closed)
                self.assertLess(stream.count, len(stream.chunks))

    async def test_gzip_and_malformed_input(self):
        valid = gzip.compress(b"content")
        for data in (b"invalid", valid[:-2], valid):
            self.response = lambda _: httpx.Response(
                200, stream=Stream([data]), headers={"content-encoding": "gzip"})
            result = await self.tool(self.url)
            if data == valid:
                self.assertEqual(result["content"], "content")
            else:
                self.assertEqual(result["status"], "error")

    async def test_empty_or_restricted(self):
        for body in ("", "<p>Loading...</p>", "<p>Please enable JavaScript</p>",
                     '<form><input type="password"></form>', "<title>Just a moment...</title>"):
            self.response = lambda _: httpx.Response(200, html="<html><body>" + body + "</body></html>")
            self.assertEqual((await self.tool(self.url))["status"], "error")

    async def test_failures_never_retried_or_cached(self):
        self.response = lambda _: httpx.Response(404)
        self.assertIn("404", (await self.tool(self.url))["message"])
        for exc in (httpx.ConnectError("failed"), httpx.ReadTimeout("timeout")):
            def fail(_):
                raise exc
            self.response = fail
            self.assertEqual((await self.tool(self.url))["status"], "error")
        self.assertEqual(len(self.requests), 3)

    async def test_deadline_includes_dns(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)
        self.dns.side_effect = slow
        with patch.object(web, "_DEADLINE", 0.01):
            result = await asyncio.wait_for(self.tool(self.url), 0.3)
        self.assertIn("timed out", result["message"])
        self.assertFalse(self.requests)

    async def test_inflight_and_cache(self):
        ready, release = asyncio.Event(), asyncio.Event()

        async def slow(_):
            ready.set()
            await release.wait()
            return httpx.Response(200, text="shared")

        self.response = slow
        first = asyncio.create_task(self.tool(self.url))
        await asyncio.wait_for(ready.wait(), 1)
        other = asyncio.create_task(self.tool(self.url))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertEqual((await other)["content"], "shared")
        self.assertEqual((await self.tool(self.url + "#section"))["content"], "shared")
        self.assertEqual(len(self.requests), 1)

    async def test_cache_controls(self):
        for directive in ("no-store", "private", "no-cache", "max-age=0"):
            self.response = lambda _: httpx.Response(200, text="fresh", headers={"cache-control": directive})
            await self.tool(self.url)
        self.assertEqual(len(self.requests), 4)

    async def test_cache_expiration_and_eviction(self):
        with patch.object(web, "time") as clock, patch.object(web, "_CACHE_PAGES", 2):
            clock.monotonic.return_value = 0
            for suffix in ("a", "b", "a", "c", "a", "b"):
                await self.tool(self.url + suffix)
            self.assertEqual(len(self.requests), 4)
            clock.monotonic.return_value = 300
            await self.tool(self.url + "b")
            self.assertEqual(len(self.requests), 5)
        with patch.object(web, "_CACHE_BYTES", 45):
            tool = web.create_web_fetch_tool()
            for suffix in ("a", "b", "a"):
                await tool(self.url + suffix)
            self.assertEqual(len(self.requests), 8)
