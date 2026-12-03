"""Unit tests for crosspost.py."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import crosspost  # noqa: E402


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        content: bytes = b"",
        json_data: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self._json_data = json_data
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        if self._json_data is None:
            return json.loads(self.content.decode("utf-8"))
        return self._json_data


class TestFeedParsing(unittest.TestCase):
    def test_parse_nitter_rss_filtering_media_and_ordering(self) -> None:
        now = datetime.now(timezone.utc)
        t1 = (now - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        t2 = (now - timedelta(hours=1)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        t3 = (now - timedelta(minutes=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")

        rss = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
          <channel>
            <title>Gelecek Bilimde</title>
            <item>
              <title>RT by @gelecekbilimde: Someone else post</title>
              <link>https://nitter.net/otheruser/status/999#m</link>
              <pubDate>{t3}</pubDate>
              <description><![CDATA[<p>Someone else post</p>]]></description>
            </item>
            <item>
              <title>Yeni yayın başlıyor!</title>
              <link>https://nitter.net/gelecekbilimde/status/222222#m</link>
              <pubDate>{t2}</pubDate>
              <description><![CDATA[
                <p>Yeni canlı yayınımız başlıyor! #Bilim #GelecekBilimde<br/>
                <a href="https://gelecekbilimde.net/yayin">gelecekbilimde.net/yayin</a>
                <a href="https://nitter.net/gelecekbilimde/status/111111#m">nitter.net/gelecekbilimde/st...</a></p>
                <img src="/pic/media%2Fsample.jpg" alt="Yayın afişi" />
                <img src="https://abs-0.twimg.com/emoji/v2/72x72/1f680.png" alt="🚀" />
              ]]></description>
            </item>
            <item>
              <title>R to @someone: Teşekkürler!</title>
              <link>https://nitter.net/gelecekbilimde/status/111111#m</link>
              <pubDate>{t1}</pubDate>
              <description><![CDATA[<p>Teşekkürler!</p>]]></description>
            </item>
          </channel>
        </rss>
        """.encode("utf-8")

        posts = crosspost.parse_feed(
            rss,
            "https://nitter.net/gelecekbilimde/rss",
            x_username="gelecekbilimde",
        )
        self.assertEqual([p.post_id for p in posts], ["111111", "222222", "999"])

        reply, original, rt = posts
        self.assertTrue(reply.is_reply)
        self.assertFalse(reply.is_retweet)

        self.assertFalse(original.is_reply)
        self.assertFalse(original.is_retweet)
        self.assertEqual(original.x_url, "https://x.com/gelecekbilimde/status/222222")
        self.assertIn("https://gelecekbilimde.net/yayin", original.text)
        self.assertIn("https://x.com/gelecekbilimde/status/111111", original.text)
        self.assertIn("#GelecekBilimde", original.text)
        # Emoji image should be ignored; only actual attachment remains
        self.assertEqual(len(original.media), 1)
        self.assertEqual(original.media[0].url, "https://nitter.net/pic/media%2Fsample.jpg")
        self.assertEqual(original.media[0].alt, "Yayın afişi")

        self.assertTrue(rt.is_retweet)

    def test_parse_atom_feed(self) -> None:
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Gelecek Bilimde</title>
          <entry>
            <id>https://x.com/gelecekbilimde/status/333333</id>
            <title>Atom entry</title>
            <link rel="alternate" href="https://x.com/gelecekbilimde/status/333333" />
            <published>2026-12-03T12:00:00Z</published>
            <content type="html">&lt;p&gt;Merhaba evren!&lt;/p&gt;</content>
          </entry>
        </feed>
        """
        posts = crosspost.parse_feed(atom, "https://rsshub.app/twitter/user/gelecekbilimde")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].post_id, "333333")
        self.assertEqual(posts[0].text, "Merhaba evren!")


class TestFormattingAndFacets(unittest.TestCase):
    def test_format_post_text_truncates_with_suffix(self) -> None:
        text = "Bu oldukça uzun bir bilim paylaşımı metnidir ve Bluesky karakter sınırını aşmalıdır. " * 6
        suffix = "https://x.com/gelecekbilimde/status/123456"
        result = crosspost.format_post_text(text, limit=300, suffix=suffix)
        self.assertLessEqual(len(result), 300)
        self.assertTrue(result.endswith(suffix))
        self.assertIn("…\n\n", result)

    def test_bsky_facets_utf8_byte_offsets_with_turkish_and_emoji(self) -> None:
        text = "🚀 Yeni çağrı: #Bilimİletişimi ve #Doğa için https://gelecekbilimde.net/basvur!"
        facets = crosspost.extract_bsky_facets(text)
        self.assertEqual(len(facets), 3)

        raw = text.encode("utf-8")
        extracted = [
            raw[f["index"]["byteStart"] : f["index"]["byteEnd"]].decode("utf-8")
            for f in facets
        ]
        self.assertEqual(
            extracted,
            ["#Bilimİletişimi", "#Doğa", "https://gelecekbilimde.net/basvur"],
        )
        self.assertEqual(facets[0]["features"][0]["tag"], "Bilimİletişimi")
        self.assertEqual(facets[1]["features"][0]["tag"], "Doğa")
        self.assertEqual(facets[2]["features"][0]["uri"], "https://gelecekbilimde.net/basvur")


class TestMediaCompression(unittest.TestCase):
    def test_prepare_image_for_bsky_compresses_oversized_image(self) -> None:
        # Generate a noisy PNG that exceeds BSKY_MAX_IMAGE_BYTES
        img = Image.effect_noise((1400, 1400), 100).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        self.assertGreater(len(png_bytes), crosspost.BSKY_MAX_IMAGE_BYTES)

        media = crosspost.DownloadedMedia(
            url="https://example.com/big.png",
            data=png_bytes,
            content_type="image/png",
            width=1400,
            height=1400,
        )
        compressed, ctype, width, height = crosspost.prepare_image_for_bsky(media)
        self.assertLessEqual(len(compressed), crosspost.BSKY_MAX_IMAGE_BYTES)
        self.assertEqual(ctype, "image/jpeg")
        self.assertIsNotNone(width)
        self.assertIsNotNone(height)


class TestSyncAndState(unittest.TestCase):
    def _sample_rss(self) -> bytes:
        pub = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        return f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <item>
              <title>Bilim haberimiz</title>
              <link>https://nitter.net/gelecekbilimde/status/555555</link>
              <pubDate>{pub}</pubDate>
              <description><![CDATA[<p>Bilim haberimiz yayında! #Bilim</p>]]></description>
            </item>
          </channel>
        </rss>
        """.encode("utf-8")

    def test_partial_failure_retries_only_failed_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            config = crosspost.Config(
                rss_urls=["https://nitter.net/gelecekbilimde/rss"],
                state_file=state_path,
                lock_file=Path(tmp) / "state.lock",
                x_username="gelecekbilimde",
                mastodon_instance="https://mastodon.social",
                mastodon_access_token="tok",
                bsky_handle="gelecekbilimde.bsky.social",
                bsky_app_password="app-pw",
            )

            session = mock.MagicMock()
            session.headers = {}
            session.get.return_value = FakeResponse(content=self._sample_rss())

            mastodon = mock.MagicMock()
            mastodon.post.return_value = "masto-101"

            bluesky = mock.MagicMock()
            bluesky.post.side_effect = RuntimeError("temporary network failure")

            # Run 1: Mastodon succeeds, Bluesky fails -> exit code 1, Mastodon ID saved
            rc1 = crosspost.run_sync(config, session=session, mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc1, 1)
            self.assertEqual(mastodon.post.call_count, 1)
            self.assertEqual(bluesky.post.call_count, 1)

            store = crosspost.StateStore(state_path)
            entry = store.get("555555")
            self.assertIsNotNone(entry)
            self.assertEqual(entry["mastodon_id"], "masto-101")
            self.assertIsNone(entry["bsky_uri"])

            # Run 2: Bluesky recovers -> ONLY Bluesky is called; Mastodon is NOT duplicated
            bluesky.post.side_effect = None
            bluesky.post.return_value = "at://did:plc:abc/app.bsky.feed.post/xyz"
            rc2 = crosspost.run_sync(config, session=session, mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc2, 0)
            self.assertEqual(mastodon.post.call_count, 1)
            self.assertEqual(bluesky.post.call_count, 2)

            store2 = crosspost.StateStore(state_path)
            entry2 = store2.get("555555")
            self.assertEqual(entry2["mastodon_id"], "masto-101")
            self.assertEqual(entry2["bsky_uri"], "at://did:plc:abc/app.bsky.feed.post/xyz")

            # Run 3: Both already posted -> neither platform called
            rc3 = crosspost.run_sync(config, session=session, mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc3, 0)
            self.assertEqual(mastodon.post.call_count, 1)
            self.assertEqual(bluesky.post.call_count, 2)

    def test_init_state_prevents_backfill_posting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            config = crosspost.Config(
                rss_urls=["https://nitter.net/gelecekbilimde/rss"],
                state_file=state_path,
                lock_file=Path(tmp) / "state.lock",
                x_username="gelecekbilimde",
                mastodon_instance="https://mastodon.social",
                mastodon_access_token="tok",
                bsky_handle="gelecekbilimde.bsky.social",
                bsky_app_password="app-pw",
            )
            session = mock.MagicMock()
            session.headers = {}
            session.get.return_value = FakeResponse(content=self._sample_rss())

            rc_init = crosspost.run_sync(config, init_state=True, session=session)
            self.assertEqual(rc_init, 0)

            mastodon = mock.MagicMock()
            bluesky = mock.MagicMock()
            rc_live = crosspost.run_sync(config, session=session, mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc_live, 0)
            mastodon.post.assert_not_called()
            bluesky.post.assert_not_called()

    def test_dry_run_does_not_post_or_write_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            config = crosspost.Config(
                rss_urls=["https://nitter.net/gelecekbilimde/rss"],
                state_file=state_path,
                lock_file=Path(tmp) / "state.lock",
                x_username="gelecekbilimde",
            )
            session = mock.MagicMock()
            session.headers = {}
            session.get.return_value = FakeResponse(content=self._sample_rss())

            rc = crosspost.run_sync(config, dry_run=True, session=session)
            self.assertEqual(rc, 0)
            self.assertFalse(state_path.exists())


class TestPlatformClients(unittest.TestCase):
    def test_mastodon_client_uploads_media_and_posts_with_idempotency(self) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [
            FakeResponse(status_code=200, json_data={"id": "media-1"}),
            FakeResponse(status_code=200, json_data={"id": "status-42"}),
        ]
        client = crosspost.MastodonClient(
            session,
            "https://mastodon.social/",
            "secret-token",
            visibility="public",
            language="tr",
        )
        media = [
            crosspost.DownloadedMedia(
                url="https://example.com/a.jpg",
                data=b"fakejpg",
                content_type="image/jpeg",
                alt="Afiş",
            )
        ]
        status_id = client.post("Merhaba #Bilim", media, idempotency_key="777")
        self.assertEqual(status_id, "status-42")
        self.assertEqual(session.post.call_count, 2)

        upload_call, status_call = session.post.call_args_list
        self.assertEqual(upload_call.args[0], "https://mastodon.social/api/v2/media")
        self.assertEqual(upload_call.kwargs["data"], {"description": "Afiş"})
        self.assertEqual(status_call.args[0], "https://mastodon.social/api/v1/statuses")
        self.assertEqual(status_call.kwargs["headers"]["Idempotency-Key"], "x-crosspost-777")
        self.assertEqual(
            status_call.kwargs["json"],
            {
                "status": "Merhaba #Bilim",
                "visibility": "public",
                "media_ids": ["media-1"],
                "language": "tr",
            },
        )

    def test_bluesky_client_creates_session_uploads_blob_and_posts_facets(self) -> None:
        session = mock.MagicMock()
        blob_ref = {"$type": "blob", "ref": {"$link": "bafkrei123"}, "mimeType": "image/jpeg", "size": 7}
        session.post.side_effect = [
            FakeResponse(json_data={"did": "did:plc:gb123", "accessJwt": "jwt-xyz"}),
            FakeResponse(json_data={"blob": blob_ref}),
            FakeResponse(json_data={"uri": "at://did:plc:gb123/app.bsky.feed.post/abc"}),
        ]
        client = crosspost.BlueskyClient(
            session,
            "https://bsky.social",
            "gelecekbilimde.bsky.social",
            "app-pass",
            language="tr",
        )
        media = [
            crosspost.DownloadedMedia(
                url="https://example.com/a.jpg",
                data=b"fakejpg",
                content_type="image/jpeg",
                alt="Grafik",
                width=800,
                height=600,
            )
        ]
        uri = client.post("Yeni yazı https://gelecekbilimde.net #Bilim", media)
        self.assertEqual(uri, "at://did:plc:gb123/app.bsky.feed.post/abc")
        self.assertEqual(session.post.call_count, 3)

        record_call = session.post.call_args_list[2]
        self.assertEqual(record_call.args[0], "https://bsky.social/xrpc/com.atproto.repo.createRecord")
        payload = record_call.kwargs["json"]
        self.assertEqual(payload["repo"], "did:plc:gb123")
        record = payload["record"]
        self.assertEqual(record["langs"], ["tr"])
        self.assertEqual(len(record["facets"]), 2)
        self.assertEqual(
            record["embed"],
            {
                "$type": "app.bsky.embed.images",
                "images": [
                    {
                        "alt": "Grafik",
                        "image": blob_ref,
                        "aspectRatio": {"width": 800, "height": 600},
                    }
                ],
            },
        )


if __name__ == "__main__":
    unittest.main()
