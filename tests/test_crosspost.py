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



def _rsshub_thread_feed() -> bytes:
    """An RSSHub feed (includeReplies=1&includeReplyContext=1) shaped like the ELIZA thread."""
    now = datetime.now(timezone.utc)
    fmt = "%a, %d %b %Y %H:%M:%S GMT"
    t_root = (now - timedelta(minutes=40)).strftime(fmt)
    t_r1 = (now - timedelta(minutes=39)).strftime(fmt)
    t_r2 = (now - timedelta(minutes=38)).strftime(fmt)
    t_other = (now - timedelta(minutes=20)).strftime(fmt)
    ctx_root = (
        "<div class=\"rsshub-reply-context\"><blockquote>"
        "<a href=\"https://x.com/gelecekbilimde/status/1001\">Gelecek Bilimde</a>"
        "<p style=\"white-space: pre-wrap\">ChatGPT'ye ya da Gemini'ye dert anlatıyor musunuz?</p>"
        "</blockquote></div>"
    )
    ctx_r1 = (
        "<div class=\"rsshub-reply-context\">"
        "<blockquote><a href=\"https://x.com/gelecekbilimde/status/1001\">Gelecek Bilimde</a><p>ChatGPT...</p></blockquote>"
        "<blockquote><a href=\"https://x.com/gelecekbilimde/status/1002\">Gelecek Bilimde</a><p>Yapay zekâya...</p></blockquote>"
        "</div>"
    )
    ctx_other = (
        "<div class=\"rsshub-reply-context\"><blockquote>"
        "<a href=\"https://x.com/someone/status/900\">Someone</a><p>Harika video!</p>"
        "</blockquote></div>"
    )
    video = (
        "<br><video width=\"720\" height=\"1280\" src='https://video.twimg.com/ext_tw_video/1/pu/vid/720x1280/eliza.mp4' "
        "controls='controls' poster='https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/eliza.jpg?name=orig'></video>"
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>ChatGPT'ye ya da Gemini'ye dert anlatıyor musunuz?</title>
        <link>https://x.com/gelecekbilimde/status/1001</link>
        <pubDate>{t_root}</pubDate>
        <description><![CDATA[ChatGPT'ye ya da Gemini'ye dert anlatıyor musunuz?<br><br>1966'da ELIZA, kullanıcılarını inandırmıştı.{video}]]></description>
      </item>
      <item>
        <title>Re @gelecekbilimde Yapay zekâya bu şekilde duygusal bağ kurmamızın adı: ELIZA etkisi.</title>
        <link>https://x.com/gelecekbilimde/status/1002</link>
        <pubDate>{t_r1}</pubDate>
        <description><![CDATA[{ctx_root}Re @gelecekbilimde Yapay zekâya bu şekilde duygusal bağ kurmamızın adı: ELIZA etkisi.<br><br>Künye<br>Sunan: Barış Bayraktar]]></description>
      </item>
      <item>
        <title>Re @gelecekbilimde Kaynaklar ve Referanslar</title>
        <link>https://x.com/gelecekbilimde/status/1003</link>
        <pubDate>{t_r2}</pubDate>
        <description><![CDATA[{ctx_r1}Re Kaynaklar ve Referanslar<br>https://builtin.com/artificial-intelligence/eliza-effect]]></description>
      </item>
      <item>
        <title>Re @someone Teşekkürler!</title>
        <link>https://x.com/gelecekbilimde/status/1004</link>
        <pubDate>{t_other}</pubDate>
        <description><![CDATA[{ctx_other}Re @someone Teşekkürler!]]></description>
      </item>
    </channel></rss>
    """.encode("utf-8")


BARIS = crosspost.Person(
    name="Barış Bayraktar",
    mastodon="@astrobaris@scicomm.xyz",
    bluesky="astrobaris.bsky.social",
)


class TestThreadsVideoMentions(unittest.TestCase):
    def test_parse_rsshub_thread_video_and_reply_context(self) -> None:
        posts = crosspost.parse_feed(
            _rsshub_thread_feed(), "http://localhost:1200/twitter/user/gelecekbilimde", x_username="gelecekbilimde"
        )
        by_id = {p.post_id: p for p in posts}
        self.assertEqual([p.post_id for p in posts], ["1001", "1002", "1003", "1004"])

        root = by_id["1001"]
        self.assertFalse(root.is_reply)
        self.assertEqual(len(root.videos), 1)
        self.assertTrue(root.videos[0].url.endswith("eliza.mp4"))
        self.assertEqual((root.videos[0].width, root.videos[0].height), (720, 1280))
        self.assertEqual(root.media, [])  # the poster frame is not an image attachment

        r1 = by_id["1002"]
        self.assertTrue(r1.is_self_reply)
        self.assertEqual(r1.reply_to_id, "1001")
        self.assertTrue(r1.text.startswith("Yapay zekâya"))  # "Re @gelecekbilimde" removed
        self.assertNotIn("ChatGPT", r1.text)  # parent quote not copied into the reply

        r2 = by_id["1003"]
        self.assertTrue(r2.is_self_reply)
        self.assertEqual(r2.reply_to_id, "1002")  # direct parent = last context link
        self.assertTrue(r2.text.startswith("Kaynaklar"))  # bare "Re " (no @user) removed too

        other = by_id["1004"]
        self.assertTrue(other.is_reply)
        self.assertFalse(other.is_self_reply)
        self.assertEqual(other.reply_to_user, "someone")

        cfg = crosspost.Config(rss_urls=[], state_file=Path("x"), lock_file=Path("y"), x_username="gelecekbilimde")
        self.assertTrue(crosspost.should_include_post(r1, cfg)[0])
        self.assertFalse(crosspost.should_include_post(other, cfg)[0])

    def test_self_reply_without_context_falls_back_to_previous_post(self) -> None:
        now = datetime.now(timezone.utc)
        fmt = "%a, %d %b %Y %H:%M:%S GMT"
        rss = f"""<?xml version="1.0"?><rss version="2.0"><channel>
          <item><title>Ana gönderi</title><link>https://nitter.net/gelecekbilimde/status/10</link>
            <pubDate>{(now - timedelta(minutes=5)).strftime(fmt)}</pubDate><description>Ana gönderi</description></item>
          <item><title>R to @gelecekbilimde: devamı</title><link>https://nitter.net/gelecekbilimde/status/11</link>
            <pubDate>{(now - timedelta(minutes=4)).strftime(fmt)}</pubDate><description>@gelecekbilimde devamı</description></item>
        </channel></rss>""".encode("utf-8")
        posts = crosspost.parse_feed(rss, "https://nitter.net/gelecekbilimde/rss", x_username="gelecekbilimde")
        self.assertTrue(posts[1].is_self_reply)
        self.assertEqual(posts[1].reply_to_id, "10")
        self.assertEqual(posts[1].text, "devamı")

    def test_apply_mentions_per_platform(self) -> None:
        text = "Sunan: Barış Bayraktar\nKurgu: Berat"
        self.assertEqual(
            crosspost.apply_mentions(text, [BARIS], "mastodon"),
            "Sunan: Barış Bayraktar (@astrobaris@scicomm.xyz)\nKurgu: Berat",
        )
        self.assertEqual(
            crosspost.apply_mentions(text, [BARIS], "bluesky"),
            "Sunan: Barış Bayraktar (@astrobaris.bsky.social)\nKurgu: Berat",
        )
        x_person = crosspost.Person(name="", x="mertx", mastodon="@mert@scicomm.xyz")
        self.assertEqual(crosspost.apply_mentions("Teşekkürler @mertx!", [x_person], "mastodon"), "Teşekkürler @mert@scicomm.xyz!")
        # No Bluesky account -> left as it is
        self.assertEqual(crosspost.apply_mentions("Teşekkürler @mertx!", [x_person], "bluesky"), "Teşekkürler @mertx!")
        # Already mentioned -> not added twice
        once = crosspost.apply_mentions(text, [BARIS], "bluesky")
        self.assertEqual(crosspost.apply_mentions(once, [BARIS], "bluesky"), once)

    def test_bsky_mention_facet_uses_did_and_byte_offsets(self) -> None:
        text = "Sunan: Barış Bayraktar (@astrobaris.bsky.social) #Bilim"
        facets = crosspost.extract_bsky_facets(text, {"astrobaris.bsky.social": "did:plc:baris"})
        mention = [f for f in facets if f["features"][0]["$type"].endswith("#mention")]
        self.assertEqual(len(mention), 1)
        span = text.encode("utf-8")[mention[0]["index"]["byteStart"] : mention[0]["index"]["byteEnd"]].decode("utf-8")
        self.assertEqual(span, "@astrobaris.bsky.social")
        self.assertEqual(mention[0]["features"][0]["did"], "did:plc:baris")

    def _config(self, tmp: str) -> crosspost.Config:
        return crosspost.Config(
            rss_urls=["http://localhost:1200/twitter/user/gelecekbilimde"],
            state_file=Path(tmp) / "state.json",
            lock_file=Path(tmp) / "state.lock",
            x_username="gelecekbilimde",
            mastodon_instance="https://scicomm.xyz",
            mastodon_access_token="tok",
            bsky_handle="gelecekbilimde.net",
            bsky_app_password="pw",
            people=[BARIS],
        )

    def _session(self) -> mock.MagicMock:
        session = mock.MagicMock()
        session.headers = {}
        feed = _rsshub_thread_feed()

        def fake_get(url, **kwargs):
            if url.endswith(".mp4"):
                resp = FakeResponse(content=b"mp4data", headers={"Content-Type": "video/mp4", "Content-Length": "7"})
                resp.iter_content = lambda chunk_size=1: iter([b"mp4data"])
                return resp
            return FakeResponse(content=feed)

        session.get.side_effect = fake_get
        return session

    def test_thread_is_posted_as_replies_with_video_and_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            mastodon = mock.MagicMock()
            mastodon.post.side_effect = ["m1", "m2", "m3"]
            bluesky = mock.MagicMock()
            bluesky.post.side_effect = ["at://did/app.bsky.feed.post/b1", "at://did/app.bsky.feed.post/b2", "at://did/app.bsky.feed.post/b3"]

            with mock.patch.object(FakeResponse, "__enter__", lambda self_: self_, create=True), mock.patch.object(
                FakeResponse, "__exit__", lambda self_, *a: False, create=True
            ):
                rc = crosspost.run_sync(config, session=self._session(), mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc, 0)
            self.assertEqual(mastodon.post.call_count, 3)  # the reply to @someone is skipped

            m_calls = mastodon.post.call_args_list
            self.assertIsNotNone(m_calls[0].kwargs["video"])
            self.assertEqual(m_calls[0].kwargs["video"].data, b"mp4data")
            self.assertEqual((m_calls[0].kwargs["video"].width, m_calls[0].kwargs["video"].height), (720, 1280))
            self.assertIsNone(m_calls[0].kwargs["in_reply_to_id"])
            self.assertEqual(m_calls[1].kwargs["in_reply_to_id"], "m1")
            self.assertEqual(m_calls[2].kwargs["in_reply_to_id"], "m2")
            self.assertIn("Barış Bayraktar (@astrobaris@scicomm.xyz)", m_calls[1].args[0])

            b_calls = bluesky.post.call_args_list
            self.assertIsNone(b_calls[0].kwargs["reply_to_uri"])
            self.assertEqual(b_calls[1].kwargs["reply_to_uri"], "at://did/app.bsky.feed.post/b1")
            self.assertEqual(b_calls[2].kwargs["reply_to_uri"], "at://did/app.bsky.feed.post/b2")
            self.assertIn("(@astrobaris.bsky.social)", b_calls[1].args[0])
            self.assertEqual(b_calls[1].kwargs["mention_handles"], ["astrobaris.bsky.social"])

    def test_reply_waits_when_parent_failed_on_that_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            mastodon = mock.MagicMock()
            mastodon.post.side_effect = ["m1", "m2", "m3"]
            bluesky = mock.MagicMock()
            bluesky.post.side_effect = RuntimeError("bsky down")
            with mock.patch.object(FakeResponse, "__enter__", lambda self_: self_, create=True), mock.patch.object(
                FakeResponse, "__exit__", lambda self_, *a: False, create=True
            ):
                rc = crosspost.run_sync(config, session=self._session(), mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc, 1)
            # Root fails on Bluesky (two attempts: with video, then the link fallback); its replies are not tried there
            self.assertEqual(bluesky.post.call_count, 2)
            self.assertEqual(mastodon.post.call_count, 3)

    def test_video_upload_failure_falls_back_to_x_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            mastodon = mock.MagicMock()
            mastodon.post.side_effect = [RuntimeError("413 too large"), "m1", "m2", "m3"]
            bluesky = mock.MagicMock()
            bluesky.post.side_effect = ["at://d/c/b1", "at://d/c/b2", "at://d/c/b3"]
            with mock.patch.object(FakeResponse, "__enter__", lambda self_: self_, create=True), mock.patch.object(
                FakeResponse, "__exit__", lambda self_, *a: False, create=True
            ):
                rc = crosspost.run_sync(config, session=self._session(), mastodon=mastodon, bluesky=bluesky)
            self.assertEqual(rc, 0)
            fallback = mastodon.post.call_args_list[1]
            self.assertTrue(fallback.args[0].endswith("https://x.com/gelecekbilimde/status/1001"))
            self.assertNotIn("video", fallback.kwargs)
            self.assertEqual(mastodon.post.call_args_list[2].kwargs["in_reply_to_id"], "m1")


class TestVideoClients(unittest.TestCase):
    def test_mastodon_posts_video_reply_and_waits_for_processing(self) -> None:
        session = mock.MagicMock()
        session.post.side_effect = [
            FakeResponse(status_code=202, json_data={"id": "vid-1"}),
            FakeResponse(status_code=200, json_data={"id": "status-9"}),
        ]
        session.get.side_effect = [FakeResponse(status_code=206, json_data={}), FakeResponse(status_code=200, json_data={})]
        client = crosspost.MastodonClient(session, "https://scicomm.xyz", "tok", language="tr")
        video = crosspost.DownloadedMedia(url="u.mp4", data=b"v", content_type="video/mp4")
        with mock.patch.object(crosspost.time, "sleep"):
            sid = client.post("Metin", [], idempotency_key="1", in_reply_to_id="parent-1", video=video)
        self.assertEqual(sid, "status-9")
        payload = session.post.call_args_list[1].kwargs["json"]
        self.assertEqual(payload["media_ids"], ["vid-1"])
        self.assertEqual(payload["in_reply_to_id"], "parent-1")
        self.assertEqual(session.post.call_args_list[0].kwargs["files"]["file"][0], "upload.mp4")

    def test_bluesky_video_reply_and_mention(self) -> None:
        session = mock.MagicMock()
        blob = {"$type": "blob", "ref": {"$link": "bafkvid"}, "mimeType": "video/mp4", "size": 1}
        session.post.side_effect = [
            FakeResponse(
                json_data={
                    "did": "did:plc:gb",
                    "accessJwt": "jwt",
                    "didDoc": {"service": [{"id": "#atproto_pds", "serviceEndpoint": "https://pds.host.bsky.network"}]},
                }
            ),
            FakeResponse(json_data={"jobId": "job-1", "state": "JOB_STATE_CREATED"}),
            FakeResponse(json_data={"uri": "at://did:plc:gb/app.bsky.feed.post/new"}),
        ]
        session.get.side_effect = [
            FakeResponse(json_data={"did": "did:plc:baris"}),  # resolveHandle
            FakeResponse(  # getRecord of the parent, which is itself a reply
                json_data={
                    "uri": "at://did:plc:gb/app.bsky.feed.post/parent",
                    "cid": "cid-parent",
                    "value": {"reply": {"root": {"uri": "at://did:plc:gb/app.bsky.feed.post/root", "cid": "cid-root"}}},
                }
            ),
            FakeResponse(json_data={"token": "service-token"}),  # getServiceAuth
            FakeResponse(json_data={"jobStatus": {"jobId": "job-1", "state": "JOB_STATE_COMPLETED", "blob": blob}}),
        ]
        client = crosspost.BlueskyClient(session, "https://bsky.social", "gelecekbilimde.net", "pw", language="tr")
        video = crosspost.DownloadedMedia(url="u.mp4", data=b"v", content_type="video/mp4", width=720, height=1280)
        with mock.patch.object(crosspost.time, "sleep"):
            uri = client.post(
                "Sunan: Barış Bayraktar (@astrobaris.bsky.social)",
                [],
                reply_to_uri="at://did:plc:gb/app.bsky.feed.post/parent",
                video=video,
                mention_handles=["astrobaris.bsky.social"],
            )
        self.assertEqual(uri, "at://did:plc:gb/app.bsky.feed.post/new")

        auth_call = session.get.call_args_list[2]
        self.assertEqual(auth_call.kwargs["params"]["aud"], "did:web:pds.host.bsky.network")
        upload_call = session.post.call_args_list[1]
        self.assertEqual(upload_call.args[0], "https://video.bsky.app/xrpc/app.bsky.video.uploadVideo")
        self.assertEqual(upload_call.kwargs["headers"]["Authorization"], "Bearer service-token")

        record = session.post.call_args_list[2].kwargs["json"]["record"]
        self.assertEqual(record["embed"]["$type"], "app.bsky.embed.video")
        self.assertEqual(record["embed"]["video"], blob)
        self.assertEqual(record["embed"]["aspectRatio"], {"width": 720, "height": 1280})
        self.assertEqual(record["reply"]["parent"], {"uri": "at://did:plc:gb/app.bsky.feed.post/parent", "cid": "cid-parent"})
        self.assertEqual(record["reply"]["root"], {"uri": "at://did:plc:gb/app.bsky.feed.post/root", "cid": "cid-root"})
        mention = [f for f in record["facets"] if f["features"][0]["$type"].endswith("#mention")]
        self.assertEqual(mention[0]["features"][0]["did"], "did:plc:baris")


if __name__ == "__main__":
    unittest.main()
