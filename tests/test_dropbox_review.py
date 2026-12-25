import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import dropbox_review as db
import footballi_uploader as bot
import large_media
import test_large_media as fixture

DATA = fixture.PAYLOAD
KEY = bytes(range(32))
SOURCE = "footballi:1079847"
DIGEST = hashlib.sha256(DATA).hexdigest()
ENV = dict(GITHUB_REPOSITORY=db.REPO, GITHUB_REF="refs/heads/main",
           GITHUB_WORKFLOW_REF=db.REPO+"/.github/workflows/uploader.yml@refs/heads/main",
           GITHUB_EVENT_NAME="schedule", FOOTBALLI_DROPBOX_LIVE="true",
           FOOTBALLI_ORIGINALS_ONLY="true", FOOTBALLI_TELEGRAM_PREVIEW_ONLY="false",
           FOOTBALLI_TELEGRAM_CHECKPOINT="false", FOOTBALLI_LARGE_MEDIA_STAGE="true")


class Reply:
    def __init__(self, value=None, code=200, headers=None, content=b"json"):
        self.value, self.status_code, self.headers, self.content = value, code, headers or {}, content
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def json(self):
        return self.value
    def iter_content(self, _):
        yield self.content


class FakeDropbox:
    plan = "basic"
    used = 0
    fail = None
    def __init__(self, folder):
        self.folder = Path(folder)
        self.calls = []
        self.rows = self.folder/"rows.json"
        self.data = self.folder/"blob"
        self.buf = bytearray()

    def entries(self):
        return json.loads(self.rows.read_text()) if self.rows.exists() else []

    def post(self, url, *, headers, data, stream, allow_redirects, timeout):
        assert not allow_redirects and timeout == (3,8)
        route = url.rsplit("/",1)[1]
        self.calls.append(route)
        if route == self.fail:
            return Reply(code=429, headers={"Retry-After":"1800"})
        if route == "token":
            assert data["grant_type"] == "refresh_token"
            return Reply({"scope":" ".join(db.SCOPES), "access_token":"offline"})
        assert headers["Authorization"] == "Bearer offline"
        if route == "get_current_account":
            return Reply({"account_id":"owner","account_type":{".tag":self.plan}})
        if route == "get_space_usage":
            return Reply({"used":self.used,"allocation":{".tag":"individual","allocated":2_000_000_000}})
        if route == "list_folder":
            return Reply({"entries":self.entries(),"has_more":False})
        if route == "delete_v2":
            args = json.loads(data)
            assert args == {"path":"id:fake","parent_rev":"abc"}
            self.rows.write_text("[]")
            self.data.unlink()
            return Reply({})
        arg = json.loads(headers["Dropbox-API-Arg"])
        if route == "download":
            assert arg == {"path":"rev:abc"}
            return Reply(headers={"Dropbox-API-Result":json.dumps(self.entries()[0])},content=self.data.read_bytes())
        if route == "start":
            self.buf.clear()
            return Reply({"session_id":"test"})
        assert arg["cursor"] == {"session_id":"test","offset":len(self.buf)}
        self.buf.extend(data)
        if route == "append_v2":
            return Reply(content=b"")
        assert route == "finish" and not self.entries()
        commit = arg["commit"]
        assert commit["mode"] == "add" and commit["strict_conflict"] and not commit["autorename"]
        self.data.write_bytes(self.buf)
        row = {".tag":"file","id":"id:fake","rev":"abc","path_lower":commit["path"],
               "name":commit["path"][1:],"size":len(self.buf),
               "content_hash":hashlib.sha256(b"".join(hashlib.sha256(self.buf[i:i+4194304]).digest()
                                                        for i in range(0,len(self.buf),4194304))).hexdigest()}
        self.rows.write_text(json.dumps([row]))
        return Reply(row)


class MultiDropbox(FakeDropbox):
    """Multiple isolated encrypted revisions, without a network or real account."""
    def __init__(self, folder):
        super().__init__(folder)
        self.files = {}
        self.n = 0

    def entries(self):
        return [row for row, body in self.files.values()]

    def post(self, url, *, headers, data, stream, allow_redirects, timeout):
        route = url.rsplit("/", 1)[1]
        if route not in {"finish", "delete_v2", "download"} or route == self.fail:
            return super().post(url, headers=headers, data=data, stream=stream,
                                allow_redirects=allow_redirects, timeout=timeout)
        assert not allow_redirects and timeout == (3,8)
        self.calls.append(route)
        if route == "delete_v2":
            arg = json.loads(data)
            row, _ = self.files[arg["path"]]
            assert arg["parent_rev"] == row["rev"]
            del self.files[arg["path"]]
            return Reply({})
        arg = json.loads(headers["Dropbox-API-Arg"])
        if route == "download":
            row, body = next((r,b) for r,b in self.files.values() if arg["path"] == "rev:"+r["rev"])
            return Reply(headers={"Dropbox-API-Result":json.dumps(row)},content=body)
        assert arg["cursor"]["offset"] == len(self.buf)
        self.buf.extend(data)
        commit = arg["commit"]
        assert commit["mode"] == "add" and commit["strict_conflict"] and not commit["autorename"]
        self.n += 1
        body = bytes(self.buf)
        row = {".tag":"file","id":f"id:fake{self.n}","rev":f"rev{self.n}","path_lower":commit["path"],
               "name":commit["path"][1:],"size":len(body),
               "content_hash":hashlib.sha256(b"".join(hashlib.sha256(body[i:i+4194304]).digest()
                                                       for i in range(0,len(body),4194304))).hexdigest()}
        assert not any(r["name"] == row["name"] for r in self.entries())
        self.files[row["id"]] = (row, body)
        return Reply(row)


def client(session, key=KEY):
    return db.BasicReview("test-app","test-refresh","owner",key,eligibility_confirmed=True,session=session)


def simulate(folder, stage):
    store = FakeDropbox(folder)
    disk = Path(folder)/"state.json"
    reviewer = bot.telegram.TelegramReview("fixture",91)
    if stage == "review":
        state, item = fixture.LargeMediaQueueTests().review_state()
        item.update(learning_factor=1,category="VIDEO")
    else:
        state = json.loads(disk.read_text())
        item, = state["originals_waiting"]
        card = state["telegram_review"]["items"][bot.telegram.source_id(item)]
        reviewer.decide(state["telegram_review"], {"from":{"id":91},
                        "message":{"chat":{"id":91,"type":"private"},"message_id":123},
                        "data":"a:"+card["button_id"]})
        bot.originals.repartition_queue(state, approvals=bot.telegram.approvals_for(state),
                                         rejected=bot.telegram.rejected_sources(state))
    youtube = Mock()
    insert = youtube.videos.return_value.insert
    insert.return_value.next_chunk.return_value = None, {"id":"mock-upload"}
    def transfer(url, referer, path, *args, **kwargs):
        Path(path).write_bytes(DATA)
        return "complete"
    with patch.dict(os.environ, ENV, clear=True), patch.object(large_media,"MIN_BYTES",1), \
         patch.object(db,"CHUNK",256*1024), patch.object(bot,"load_state",return_value=state), \
         patch.object(bot,"save_state"), patch.object(bot.telegram.TelegramReview,"from_env",return_value=reviewer), \
         patch.object(reviewer,"call",return_value={"message_id":123}) as send, \
         patch.object(reviewer,"refresh_keyboard"),patch.object(reviewer,"send_preview_probe"), \
         patch.object(bot,"extract_video_page_details",return_value=item.copy()), \
         patch.object(bot.originals,"audit_with_ai",return_value="approved"), \
         patch.object(bot.media_utils,"inspect_audio_file",return_value=(None,-1)) as audio, \
         patch.object(bot,"get_exact_video_dimensions",return_value=(1280,720,245)), \
         patch.object(large_media,"probe",return_value=large_media.Representation(len(DATA),fixture.ETAG)), \
         patch.object(large_media,"download",side_effect=transfer) as download, \
         patch.object(bot,"get_youtube_client",return_value=youtube), \
         patch.object(bot,"fetch_channel_existing_videos",return_value=[]), \
         patch.object(bot,"MediaFileUpload",side_effect=lambda path,**kw:Path(path).read_bytes()), \
         patch.object(bot,"call_generate_seo",return_value={"title":item["title"]}), \
         patch.object(bot,"call_prepare_thumbnail",return_value=None),patch.object(bot,"add_video_to_playlists"):
        bot.process_large_media(handoff=client(store))
        assert audio.called
        if stage == "review":
            send.assert_called_once()
            insert.assert_not_called()
            download.assert_called_once()
            assert store.calls.count("append_v2")==4 and DATA[:128] not in store.data.read_bytes()
            disk.write_text(json.dumps(state))
            assert "test-refresh" not in disk.read_text() and "fb1-" not in disk.read_text()
        else:
            bot.process_large_media(handoff=client(store))
            insert.assert_called_once()
            assert insert.call_args.kwargs["media_body"] == DATA
            download.assert_not_called()
            assert store.calls.count("delete_v2")==1 and not store.entries()


@patch.dict(os.environ, ENV, clear=True)
@patch.object(large_media,"MIN_BYTES",1)
@patch.object(db,"CHUNK",256*1024)
class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = FakeDropbox(tmp.name)
        self.file = self.root/"file"
        self.file.write_bytes(DATA)
        self.target = self.root/"output"
        self.item,self.card,self.state = fixture.state_with_approval(DIGEST)
        self.item["exact_mp4"]=True
        self.waiting = dict(self.card,status="waiting")

    def stage(self):
        return client(self.store).stage(SOURCE,self.waiting,self.file)

    def test_two_processes(self):
        for stage in ("review","publish"):
            subprocess.run([sys.executable,"-B","-c",
                            "import sys, test_dropbox_review as t; t.simulate(*sys.argv[1:])",
                            str(self.root),stage],check=True,timeout=25,
                           env={"PYTHONPATH":os.pathsep.join([str(Path.cwd()),str(Path(__file__).parent)]),
                                "PATH":"/usr/bin:/bin","HOME":str(self.root)})

    def test_guards_and_capacity(self):
        for var in ("GITHUB_REF","GITHUB_EVENT_NAME","GITHUB_REPOSITORY","GITHUB_WORKFLOW_REF","FOOTBALLI_DROPBOX_LIVE"):
            with patch.dict(os.environ,{var:"untrusted"}):
                self.assertFalse(self.stage())
        self.assertFalse(db.BasicReview("x","y","owner",KEY,session=self.store).health())
        self.assertEqual(self.store.calls,[])
        self.store.plan = "plus"
        self.assertFalse(self.stage())
        self.store.plan = "basic"
        self.store.used = 1_500_000_000
        self.assertFalse(self.stage())
        self.store.used = 0
        self.assertTrue(client(self.store).health())
        with patch.object(db,"CAP",len(DATA)):
            self.assertFalse(self.stage())
        self.assertNotIn("start",self.store.calls)

    def test_multiple_hash_blocks_and_changed_session_bytes(self):
        data = DATA*5+b"tail"
        self.file.write_bytes(data)
        _,card,_ = fixture.state_with_approval(hashlib.sha256(data).hexdigest())
        waiting = dict(card,status="waiting")
        self.assertFalse(client(self.store).stage(SOURCE,self.waiting,self.file))
        self.assertTrue(client(self.store).stage(SOURCE,waiting,self.file))
        self.assertTrue(client(self.store).restore(SOURCE,card,self.target))
        self.assertTrue(self.target.read_bytes()==data)
        self.assertEqual(self.store.calls.count("finish"),1)

    def test_partial_and_rate_limit(self):
        self.store.fail="append_v2"
        h = client(self.store)
        self.assertFalse(h.stage(SOURCE,self.waiting,self.file))
        self.assertEqual(h.retry_after,1800)
        self.assertFalse(h.health())
        self.assertEqual(self.store.calls.count("append_v2"),1)
        self.assertNotIn("finish", self.store.calls)
        self.assertFalse(self.store.entries())
        h = client(self.store)
        h.remaining = 2
        self.assertFalse(h.health())
        self.assertEqual(h.remaining,0)

    def test_tamper_wrong_approval_and_rejection(self):
        self.assertTrue(self.stage())
        self.assertFalse(self.stage())
        self.assertFalse(client(self.store,b"z"*32).restore(SOURCE,self.card,self.target))
        for card in (self.waiting,dict(self.card,generation=42),dict(self.card,approval={})):
            self.assertFalse(client(self.store).restore(SOURCE,card,self.target))
        data=self.store.data.read_bytes()
        self.store.data.write_bytes(data[:-1]+bytes([data[-1]^1]))
        self.assertFalse(client(self.store).restore(SOURCE,self.card,self.target))
        self.assertFalse(self.target.exists())
        self.store.data.write_bytes(data)
        client(self.store).prune({SOURCE:dict(self.card,status="rejected")})
        self.assertEqual(self.store.calls.count("delete_v2"),1)

    def test_ttl_and_forged_label(self):
        self.assertTrue(self.stage())
        row, = self.store.entries()
        with patch.object(time,"time",return_value=time.time()+86401):
            self.assertFalse(client(self.store).restore(SOURCE,self.card,self.target))
            self.store.rows.write_text(json.dumps([dict(row,content_hash="f"*64)]))
            client(self.store).prune({})
            self.assertNotIn("delete_v2",self.store.calls)
            self.store.rows.write_text(json.dumps([row]))
            client(self.store).prune({})
            self.assertEqual(self.store.calls.count("delete_v2"),1)

    def test_late_approval_of_new_long_review_uploads_from_cache_in_same_worker(self):
        state, item = fixture.LargeMediaQueueTests().review_state()
        item.update(learning_factor=1, category="VIDEO")
        reviewer = bot.telegram.TelegramReview("fixture",91)
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.return_value = None, {"id":"mock-same-run"}
        def transfer(url, referer, path, *args, **kwargs):
            Path(path).write_bytes(DATA)
            return "complete"
        def poll(state, persist, **kwargs):
            card = state["telegram_review"]["items"][bot.telegram.source_id(item)]
            reviewer.record_decision(card,"a")
            persist()
        with patch.dict(os.environ,{"FOOTBALLI_LATE_REVIEW_POLL":"true"}), \
             patch.object(bot,"load_state",return_value=state), patch.object(bot,"save_state"), \
             patch.object(bot.telegram.TelegramReview,"from_env",return_value=reviewer), \
             patch.object(reviewer,"call",return_value={"message_id":123}), \
             patch.object(reviewer,"poll",side_effect=poll) as decisions, patch.object(reviewer,"flush_receipts"), \
             patch.object(reviewer,"refresh_keyboard"), patch.object(reviewer,"send_preview_probe"), \
             patch.object(bot,"extract_video_page_details",return_value=item.copy()), \
             patch.object(bot.originals,"audit_with_ai",return_value="approved"), \
             patch.object(bot.media_utils,"inspect_audio_file",return_value=(None,-1)), \
             patch.object(bot,"get_exact_video_dimensions",return_value=(1280,720,245)), \
             patch.object(large_media,"probe",return_value=large_media.Representation(len(DATA),fixture.ETAG)), \
             patch.object(large_media,"download",side_effect=transfer) as download, \
             patch.object(bot,"get_youtube_client",return_value=youtube), patch.object(bot,"fetch_channel_existing_videos",return_value=[]), \
             patch.object(bot,"MediaFileUpload",side_effect=lambda path,**kw:Path(path).read_bytes()), \
             patch.object(bot,"call_generate_seo",return_value={"title":item["title"]}), \
             patch.object(bot,"call_prepare_thumbnail",return_value=None),patch.object(bot,"add_video_to_playlists"):
            bot.process_large_media(handoff=client(self.store))
        decisions.assert_called_once()
        download.assert_called_once()
        insert.assert_called_once()
        self.assertEqual(insert.call_args.kwargs["media_body"],DATA)
        self.assertEqual(state["telegram_review"]["items"][bot.telegram.source_id(item)]["status"],"published")
        self.assertFalse(self.store.entries())

    def test_three_cached_approved_uploads_before_uncached_origin(self):
        store = MultiDropbox(self.root)
        items, cards, payloads = [], {}, {}
        # The first eligible approved file is uncached. It must not cause
        # an origin download before the next three already-reviewed files.
        for n in range(4):
            body = DATA + bytes([n])*32
            item, _, _ = fixture.state_with_approval(hashlib.sha256(body).hexdigest())
            item["url"] = f"https://footballi.net/video/{123450+n}"
            item["mp4_url"] = f"https://vod.cdnboks.com/clip{n}.mp4"
            item["title"] = f"گفتگو با مربی درباره مسابقه {n}"
            item["exact_mp4"] = True
            item["video_id"] = 123450+n
            source = bot.telegram.source_id(item)
            card = fixture.owner_card(item, hashlib.sha256(body).hexdigest())
            items.append(item)
            cards[source] = card
            payloads[source] = body
        self.state["pending_queue"] = items
        self.state["telegram_review"]["items"] = cards
        writer = client(store)
        for item in items[1:]:
            source = bot.telegram.source_id(item)
            self.file.write_bytes(payloads[source])
            waiting = dict(cards[source],status="waiting")
            self.assertTrue(writer.stage(source,waiting,self.file))
        self.assertEqual(writer.transfers,3)
        source = bot.telegram.source_id(items[0])
        self.file.write_bytes(payloads[source])
        self.assertFalse(writer.stage(source,dict(cards[source],status="waiting"),self.file))
        self.assertEqual(len(store.entries()),3)
        self.assertLessEqual(len(store.calls),48)
        self.assertFalse(any(DATA[:128] in body for _,body in store.files.values()))
        reader = client(store)
        youtube = Mock()
        insert = youtube.videos.return_value.insert
        insert.return_value.next_chunk.side_effect = [(None,{"id":f"mock-upload-{n}"}) for n in range(1,4)]
        with patch.object(bot,"load_state",return_value=self.state), patch.object(bot,"save_state"), \
             patch.object(large_media,"probe") as probe, patch.object(large_media,"download") as origin, \
             patch.object(bot,"get_youtube_client",return_value=youtube), \
             patch.object(bot,"fetch_channel_existing_videos",return_value=[]), \
             patch.object(bot,"MediaFileUpload",side_effect=lambda path,**kw:Path(path).read_bytes()), \
             patch.object(bot,"get_exact_video_dimensions",return_value=(1280,720,240)), \
             patch.object(bot.media_utils,"inspect_audio_file",return_value=(None,-1)), \
             patch.object(bot,"call_generate_seo",return_value={"title":"گفتگو با مربی"}), \
             patch.object(bot,"call_prepare_thumbnail",return_value=None), \
             patch.object(bot,"add_video_to_playlists"):
            bot.process_large_media(handoff=reader)
        probe.assert_not_called()
        origin.assert_not_called()
        self.assertEqual(insert.call_count,3)
        self.assertEqual([x.kwargs["media_body"] for x in insert.call_args_list],
                         [payloads[f"footballi:{123450+n}"] for n in range(1,4)])
        self.assertEqual([cards[f"footballi:{123450+n}"]["status"] for n in range(4)],
                         ["approved","published","published","published"])
        self.assertEqual(reader.transfers,3)
        self.assertFalse(store.entries())

    def test_cached_batch_stops_after_uncertain_upload_or_quota(self):
        for result in ("upload_uncertain","quota"):
            with self.subTest(result=result):
                item, card, state = fixture.state_with_approval(DIGEST)
                item["exact_mp4"]=True
                other = dict(item,url="https://footballi.net/video/123459",
                             mp4_url="https://vod.cdnboks.com/other.mp4")
                state["pending_queue"].append(other)
                state["telegram_review"]["items"][bot.telegram.source_id(other)] = fixture.owner_card(other,DIGEST)
                handoff = Mock()
                handoff.restore.return_value=True
                def publication(*args, **kwargs):
                    if result=="quota":
                        state["quota_exhausted_date"]=bot.get_quota_reset_key()
                    else:
                        card["status"]="upload_uncertain"
                with patch.object(bot,"load_state",return_value=state), patch.object(bot,"save_state"), \
                     patch.object(bot,"publish_large_file",side_effect=publication) as publish, \
                     patch.object(large_media,"probe") as probe:
                    bot.process_large_media(handoff=handoff)
                handoff.restore.assert_called_once()
                publish.assert_called_once()
                probe.assert_not_called()

    def test_error_preserves_approved_source_fallback(self):
        self.store.fail="get_space_usage"
        with patch.object(bot,"load_state",return_value=self.state), patch.object(bot,"save_state"), \
             patch.object(large_media,"probe",return_value=large_media.Representation(len(DATA),fixture.ETAG)), \
             patch.object(large_media,"download",return_value="complete") as transfer, \
             patch.object(bot,"publish_large_file") as publish:
            bot.process_large_media(handoff=client(self.store))
            transfer.assert_called_once()
            publish.assert_called_once()
            self.assertEqual(self.card["status"],"approved")
            self.assertEqual(self.store.calls.count("get_space_usage"),1)
