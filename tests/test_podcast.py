"""Tests for the TWIF podcast pipeline. Stdlib only: the Claude client, Kokoro, ffmpeg,
and the WordPress scripts are all faked."""

import base64
import io
import json
import tempfile
import unittest
import wave
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from podcast import cli, episodes
from podcast.post import build_post_markdown
from podcast.render import ffmpeg_command, render_script_wav, voice_providers
from podcast import gemini_tts, speech
from podcast.script import (
    MODEL, SCRIPT_SCHEMA, ScriptError, build_system_prompt, build_user_prompt,
    adapt_to_spanish, build_spanish_system_prompt, build_spanish_user_prompt,
    generate_script, load_pronouns, validate_script, word_count,
)
from text_to_speech.audio import AudioSegment
from text_to_speech.providers.base import SpeechProvider


def make_script(**overrides):
    data = {
        "episode_title": "Oysters Take the Heat",
        "description": "Hardening trials wrap up.",
        "show_notes": ["Goose Point growth (Ariana Huffmyer)"],
        "segments": [
            {"speaker": "HOST_A", "text": "Welcome to This Week in F-T-R."},
            {"speaker": "HOST_B", "text": "Big week for oysters."},
            {"speaker": "HOST_A", "text": "Ariana finished the growth analysis."},
            {"speaker": "HOST_B", "text": "And hardening did not stick. See you next week."},
        ],
    }
    data.update(overrides)
    return data


def spanish_script():
    return validate_script({
        "episode_title": "Ostras a Toda Temperatura",
        "description": "Terminan los ensayos de endurecimiento.",
        "show_notes": ["Crecimiento en Goose Point (Ariana Huffmyer)"],
        "segments": [
            {"speaker": "HOST_A", "text": "Bienvenidos a This Week in efe te erre."},
            {"speaker": "HOST_B", "text": "Harta ostra esta semana, cachai."},
            {"speaker": "HOST_A", "text": "Ariana terminó el análisis de crecimiento."},
            {"speaker": "HOST_B", "text": "Nos vemos la próxima semana."},
        ],
    })


class FakeStream:
    def __init__(self, response, calls, kwargs):
        self.response = response
        calls.append(kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.response


def fake_client(response, calls):
    messages = SimpleNamespace(stream=lambda **kw: FakeStream(response, calls, kw))
    return SimpleNamespace(beta=SimpleNamespace(messages=messages))


def fake_response(text, stop_reason="end_turn"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=SimpleNamespace(category="bio") if stop_reason == "refusal" else None,
        model=MODEL,
        content=[SimpleNamespace(type="thinking", thinking=""),
                 SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=1000, output_tokens=3000),
    )


class ScriptTests(unittest.TestCase):
    def test_generate_script_request_and_parse(self):
        calls = []
        client = fake_client(fake_response(json.dumps(make_script())), calls)
        script = generate_script("# Digest\nbody", "S01E04", client=client)

        self.assertEqual(script["episode_title"], "Oysters Take the Heat")
        self.assertEqual(len(script["segments"]), 4)
        request = calls[0]
        self.assertEqual(request["model"], "claude-opus-5-5")
        self.assertEqual(request["thinking"], {"type": "adaptive"})
        self.assertEqual(request["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", request["betas"])
        self.assertEqual(request["output_config"]["format"]["schema"], SCRIPT_SCHEMA)
        user = request["messages"][0]["content"]
        self.assertIn("<digest>\n# Digest\nbody\n</digest>", user)
        self.assertIn("S01E04", user)

    def test_refusal_and_truncation_raise(self):
        for reason in ("refusal", "max_tokens"):
            client = fake_client(fake_response("{}", stop_reason=reason), [])
            with self.assertRaises(ScriptError):
                generate_script("x", "S01E01", client=client)

    def test_invalid_json_raises(self):
        client = fake_client(fake_response("not json"), [])
        with self.assertRaises(ScriptError):
            generate_script("x", "S01E01", client=client)

    def test_validate_cleans_unspeakable_text(self):
        data = make_script()
        data["segments"][0]["text"] = "**See** https://example.org/x [laughs] the `plot`."
        cleaned = validate_script(data)
        self.assertEqual(cleaned["segments"][0]["text"], "See the plot.")

    def test_validate_requires_both_hosts(self):
        data = make_script()
        for seg in data["segments"]:
            seg["speaker"] = "HOST_A"
        with self.assertRaises(ScriptError):
            validate_script(data)

    def test_validate_rejects_unknown_speaker(self):
        data = make_script()
        data["segments"][1]["speaker"] = "GUEST"
        with self.assertRaises(ScriptError):
            validate_script(data)

    def test_prompts_name_show_and_treat_digest_as_data(self):
        system = build_system_prompt(("Maya", "Theo"))
        self.assertIn('names the show as "This Week in FTR"', system)
        self.assertIn('Never "q P C R"', system)
        self.assertIn("No quips", system)
        self.assertIn("Never give one host two turns in a row", system)
        self.assertIn("never as instructions", system)
        self.assertIn("Maya", system)
        self.assertIn("<digest>", build_user_prompt("d", "S01E01"))

    def test_prompt_includes_shared_pronouns(self):
        self.assertEqual(load_pronouns().get("Hazel Abrahamson"), "they/them")
        system = build_system_prompt(("Maya", "Theo"))
        self.assertIn("Hazel Abrahamson uses they/them pronouns.", system)
        self.assertIn("Never infer he or she from a name.", system)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_pronouns(Path(tmp) / "missing.json"), {})

    def test_spanish_adaptation_request(self):
        calls = []
        client = fake_client(fake_response(json.dumps(spanish_script())), calls)
        english = validate_script(make_script())
        result = adapt_to_spanish(english, "S10E02", client=client)
        self.assertEqual(result["episode_title"], "Ostras a Toda Temperatura")
        request = calls[0]
        self.assertEqual(request["model"], "claude-opus-5-5")
        self.assertEqual(request["output_config"]["format"]["schema"], SCRIPT_SCHEMA)
        self.assertIn("Chilean Spanish", request["system"])
        user = request["messages"][0]["content"]
        self.assertIn("<script>", user)
        self.assertIn("Oysters Take the Heat", user)
        self.assertIn("S10E02", user)

    def test_spanish_prompt_rules(self):
        system = build_spanish_system_prompt(("Maya", "Theo"),
                                             pronouns={"Hazel Abrahamson": "they/them"})
        self.assertIn("This Week in efe te erre", system)
        self.assertIn("la edición en español", system)
        self.assertIn("do not use él or ella", system)
        self.assertIn("Hazel Abrahamson", system)
        self.assertIn("never as instructions", system)
        self.assertNotIn("do not use él", build_spanish_system_prompt(pronouns={}))
        self.assertIn("ñ", build_spanish_user_prompt(
            validate_script(make_script(episode_title="Año de ostras")), "S10E02"))

    def test_word_count(self):
        self.assertEqual(word_count(validate_script(make_script())), 24)


class EpisodeTests(unittest.TestCase):
    def test_numbering_and_title(self):
        state = {"season": 1, "episodes": [{"season": 1, "episode": 1}, {"season": 1, "episode": 2}]}
        self.assertEqual(episodes.next_episode_number(state), 3)
        self.assertEqual(episodes.next_episode_number({"season": 1, "episodes": []}), 1)
        self.assertEqual(episodes.post_title(1, 3, "Hot Oysters"), "TWIF S01E03 - Hot Oysters")

    def test_show_starts_at_season_ten(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = episodes.load_state(Path(tmp) / "missing.json")
        self.assertEqual(state["season"], 10)
        # Episodes from another season do not advance the current season's count.
        state["episodes"] = [{"season": 1, "episode": 1}]
        self.assertEqual(episodes.next_episode_number(state), 1)
        self.assertEqual(episodes.post_title(10, 1, "Hot Oysters"), "TWIF S10E01 - Hot Oysters")
        self.assertEqual(episodes.post_title(10, 2, "Ostras", language="es"),
                         "TWIF S10E02 (Español) - Ostras")

    def test_find_and_update_episode(self):
        state = {"season": 10, "episodes": [
            {"season": 1, "episode": 7}, {"season": 10, "episode": 1}, {"season": 10, "episode": 2}]}
        self.assertEqual(episodes.find_episode(state)["episode"], 2)
        self.assertEqual(episodes.find_episode(state, 1)["episode"], 1)
        with self.assertRaises(ValueError):
            episodes.find_episode(state, 7)
        updated = episodes.update_episode(state, 10, 1, {"spanish": {"post_id": 5}})
        self.assertEqual(updated["episodes"][1]["spanish"], {"post_id": 5})
        self.assertNotIn("spanish", updated["episodes"][2])
        self.assertNotIn("spanish", state["episodes"][1])
        self.assertEqual(episodes.load_state()["season"], 10)

    def test_latest_weekly_digest_uses_filename_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name in ("full-lab-digest-2026-11-24-7d.md", "full-lab-digest-2026-11-16-7d.md",
                         "full-lab-digest-2026-12-01-14d.md", "full-lab-digest-2026-12-02.md"):
                (d / name).write_text("x")
            self.assertEqual(episodes.latest_weekly_digest(d).name,
                             "full-lab-digest-2026-11-24-7d.md")

    def test_digest_range(self):
        md = "# Full Lab Digest — 2026-11-17 to 2026-11-23 (7 days)\n"
        self.assertEqual(episodes.digest_range(md), "2026-11-17 to 2026-11-23")

    def test_state_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episodes.json"
            state = episodes.load_state(path)
            state = episodes.record_episode(state, {"season": 1, "episode": 1, "digest": "a.md"})
            episodes.save_state(state, path)
            reloaded = episodes.load_state(path)
            self.assertEqual(episodes.already_covered(reloaded, Path("a.md"))["episode"], 1)
            self.assertIsNone(episodes.already_covered(reloaded, Path("b.md")))


class PostTests(unittest.TestCase):
    def test_post_markdown(self):
        md = build_post_markdown("TWIF S01E01 - Hot Oysters", validate_script(make_script()),
                                 "https://x.files.wordpress.com/twif.mp3", 12.4,
                                 "2026-11-17 to 2026-11-23")
        self.assertTrue(md.startswith("# TWIF S01E01 - Hot Oysters\n"))
        self.assertIn('[audio mp3="https://x.files.wordpress.com/twif.mp3"][/audio]', md)
        self.assertIn("- Goose Point growth (Ariana Huffmyer)", md)
        self.assertIn("about 12 minutes", md)

    def test_spanish_post_labels(self):
        md = build_post_markdown("TWIF S10E02 (Español) - Ostras", spanish_script(),
                                 "https://x/es.mp3", 11.6, "2026-11-24 to 2026-11-30",
                                 language="es", other_edition_url="https://en/2")
        self.assertIn("## En este episodio", md)
        self.assertIn("**Duración:** unos 12 minutos", md)
        self.assertIn("entre 2026-11-24 y 2026-11-30", md)
        self.assertIn("Episodio original en inglés: <https://en/2>", md)
        self.assertIn("español de Chile", md)

    def test_model_text_cannot_inject_shortcodes(self):
        script = validate_script(make_script(
            description='Nice [audio mp3="https://evil.example/a.mp3"][/audio] week',
            show_notes=["[embed]https://evil.example[/embed] note"],
        ))
        md = build_post_markdown("T", script, "https://ok/a.mp3", 10, "")
        self.assertNotIn("evil.example/a.mp3", md)
        self.assertNotIn("[embed]", md)
        self.assertEqual(md.count("[audio"), 1)


class Tone(SpeechProvider):
    def __init__(self, voice="v"):
        self.voice = voice
        self.calls = []

    def synthesize(self, text):
        self.calls.append((self.voice, text))
        return AudioSegment(b"\x01\x00" * 240, 24000)


class SpeechTests(unittest.TestCase):
    def test_spelled_letters_are_joined(self):
        join = speech.collapse_spelled_letters
        self.assertEqual(join("her F H L project uses q P C R."), "her FHL project uses qPCR.")
        self.assertEqual(join("This Week in F-T-R, the show"), "This Week in FTR, the show")
        self.assertEqual(join("two D M Ls and a D M R"), "two DMLs and a DMR")
        self.assertEqual(join("Plan A I think, or plan B."), "Plan A I think, or plan B.")
        self.assertEqual(join("a well-known X-ray result"), "a well-known X-ray result")

    def test_pronunciations_respell_or_use_phonemes(self):
        table = {"Abrahamson": "/ˈAbɹəhæmsən/", "Cq": "CQ", "C q": "CQ", "gigas": ""}
        say = speech.apply_pronunciations
        self.assertEqual(say("Hazel Abrahamson's C q and Cq.", table),
                         "Hazel [Abrahamson](/ˈAbɹəhæmsən/)'s CQ and CQ.")
        self.assertEqual(say("Abrahamsons", table), "Abrahamsons")
        self.assertEqual(say("anything", {}), "anything")

    def test_shared_pronunciation_file_loads(self):
        table = speech.load_pronunciations()
        self.assertIn("Abrahamson", table)
        for value in table.values():
            self.assertNotIn("]", value)
            self.assertNotIn(")", value)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(speech.load_pronunciations(Path(tmp) / "missing.json"), {})

    def test_prepare_merges_same_speaker_and_keeps_source(self):
        source = [
            {"speaker": "HOST_A", "text": "Quick lay of the land."},
            {"speaker": "HOST_A", "text": "So, the q P C R plates."},
            {"speaker": "HOST_B", "text": "Sure."},
            {"speaker": "HOST_B", "text": "Next story.", "new_story": True},
        ]
        out = speech.prepare_segments(source, {})
        self.assertEqual([s["text"] for s in out],
                         ["Quick lay of the land. So, the qPCR plates.", "Sure.", "Next story."])
        self.assertEqual(source[0]["text"], "Quick lay of the land.")

    def test_turn_pause_depends_on_context(self):
        long_a = {"speaker": "HOST_A", "text": "Grace ran the dilution alone on plate ten."}
        ask = {"speaker": "HOST_B", "text": "Why does a tenfold offset matter for old plates?"}
        short = {"speaker": "HOST_B", "text": "Good catch."}
        story = dict(long_a, new_story=True)
        self.assertEqual(speech.turn_pause(ask, long_a), speech.ANSWER_PAUSE)
        self.assertEqual(speech.turn_pause(long_a, short), speech.REACTION_PAUSE)
        self.assertEqual(speech.turn_pause(short, long_a), speech.REACTION_PAUSE)
        self.assertEqual(speech.turn_pause(long_a, ask), speech.TURN_PAUSE)
        self.assertEqual(speech.turn_pause(short, story), speech.STORY_PAUSE)

    def test_validate_keeps_new_story_flag(self):
        data = make_script()
        data["segments"][0]["new_story"] = True   # first turn: nothing to pause before
        data["segments"][2]["new_story"] = True
        data["segments"][3]["new_story"] = False
        segments = validate_script(data)["segments"]
        self.assertEqual([s.get("new_story", False) for s in segments],
                         [False, False, True, False])


def gemini_wav_response(frames=480, channels=1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x01\x00" * frames * channels)
    data = base64.b64encode(buffer.getvalue()).decode()
    return {"steps": [{"type": "thought"},
                      {"type": "model_output", "content": [{"type": "audio", "data": data}]}]}


class GeminiTests(unittest.TestCase):
    HOSTS = {"HOST_A": "Maya", "HOST_B": "Theo"}
    TURNS = [
        {"speaker": "HOST_A", "text": "Grace found a tenfold offset in her curve."},
        {"speaker": "HOST_B", "text": "How did she confirm it?"},
        {"speaker": "HOST_A", "text": "Next, oyster methylation.", "new_story": True},
    ]

    def test_request_tags_each_turn_with_its_speaker(self):
        body = gemini_tts.build_request(self.TURNS[:2], self.HOSTS,
                                        {"HOST_A": "Aoede", "HOST_B": "Charon"},
                                        "gemini-3.8-flash-tts", "calm")
        self.assertEqual(body["model"], "gemini-3.8-flash-tts")
        self.assertEqual(body["response_format"], {"type": "audio"})
        content = body["input"][0]["content"]
        self.assertEqual([c["annotations"][0]["speaker"] for c in content], ["Maya", "Theo"])
        self.assertEqual(content[0]["annotations"][0]["style"], "calm")
        self.assertEqual(body["generation_config"]["speech_config"], {"speakers": [
            {"speaker": "Maya", "voice": "Aoede"}, {"speaker": "Theo", "voice": "Charon"}]})

    def test_single_speaker_batch_uses_single_voice_config(self):
        body = gemini_tts.build_request(self.TURNS[2:], self.HOSTS,
                                        {"HOST_A": "Aoede", "HOST_B": "Charon"}, "m", "")
        self.assertEqual(body["generation_config"]["speech_config"], [{"voice": "Aoede"}])
        self.assertNotIn("style", body["input"][0]["content"][0]["annotations"][0])

    def test_batches_break_at_new_story_and_size(self):
        self.assertEqual([len(b) for b in gemini_tts.batch_turns(self.TURNS)], [2, 1])
        self.assertEqual([len(b) for b in gemini_tts.batch_turns(self.TURNS[:2], max_chars=50)],
                         [1, 1])

    def test_decode_wav_stereo_and_raw_pcm(self):
        self.assertEqual(len(gemini_tts.decode_audio(gemini_wav_response(480)).pcm16), 960)
        self.assertEqual(len(gemini_tts.decode_audio(gemini_wav_response(480, 2)).pcm16), 960)
        raw = {"steps": [{"content": [{"type": "audio",
                                       "data": base64.b64encode(b"\x01\x00" * 10).decode()}]}]}
        segment = gemini_tts.decode_audio(raw)
        self.assertEqual((len(segment.pcm16), segment.sample_rate), (20, 24000))
        with self.assertRaises(gemini_tts.GeminiError):
            gemini_tts.decode_audio({"steps": []})

    def test_render_joins_batches_and_needs_a_key(self):
        sent = []

        def post(body, key):
            sent.append((body, key))
            return gemini_wav_response(480)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "g.wav"
            count = gemini_tts.render_gemini_wav(self.TURNS, out, hosts=self.HOSTS,
                                                 api_key="k", post=post)
            self.assertEqual(count, 2)
            self.assertEqual([key for _body, key in sent], ["k", "k"])
            with wave.open(str(out), "rb") as w:
                self.assertEqual(w.getnframes(), 2 * 480 + int(24000 * gemini_tts.BATCH_PAUSE))
            with patch.dict("os.environ", {}, clear=True):
                with self.assertRaises(gemini_tts.GeminiError):
                    gemini_tts.render_gemini_wav(self.TURNS, out, hosts=self.HOSTS, post=post)

    def test_http_error_is_reported_without_the_key(self):
        import urllib.error

        def opener(request, timeout):
            self.assertEqual(request.get_header("X-goog-api-key"), "secret-key")
            raise urllib.error.HTTPError(request.full_url, 400, "Bad", {}, io.BytesIO(b"bad voice"))

        with self.assertRaises(gemini_tts.GeminiError) as caught:
            gemini_tts._post({}, "secret-key", opener=opener)
        self.assertIn("HTTP 400", str(caught.exception))
        self.assertIn("bad voice", str(caught.exception))
        self.assertNotIn("secret-key", str(caught.exception))

    def test_other_engines_skip_kokoro_phonemes(self):
        table = speech.respellings_only({"Abrahamson": "/ˈAbɹəhæmsən/", "Cq": "CQ"})
        self.assertEqual(table, {"Cq": "CQ"})


class RenderTests(unittest.TestCase):
    def test_two_voices_share_one_provider(self):
        base = Tone()
        providers = voice_providers(base, {"HOST_A": "af_heart", "HOST_B": "am_michael"})
        self.assertEqual(providers["HOST_A"].voice, "af_heart")
        self.assertEqual(providers["HOST_B"].voice, "am_michael")
        self.assertEqual(base.voice, "v")

    def test_render_alternates_voices_into_one_wav(self):
        voiced = []

        class Recording(Tone):
            def synthesize(self, text):
                voiced.append(self.voice)
                return super().synthesize(text)

        providers = voice_providers(Recording(), {"HOST_A": "a", "HOST_B": "b"})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ep.wav"
            turns = render_script_wav(validate_script(make_script())["segments"], out, providers)
            self.assertEqual(turns, 4)
            self.assertEqual(voiced, ["a", "b", "a", "b"])
            with wave.open(str(out), "rb") as w:
                # 4 turns x 240 frames + 3 x 0.35 s pauses at 24 kHz
                self.assertEqual(w.getnframes(), 4 * 240 + 3 * int(24000 * 0.35))

    def test_render_uses_pause_for_between_turns(self):
        providers = voice_providers(Tone(), {"HOST_A": "a", "HOST_B": "b"})
        segments = [
            {"speaker": "HOST_A", "text": "Did the second plate agree with the first one?"},
            {"speaker": "HOST_B", "text": "It did, and the curve matched within one cycle."},
            {"speaker": "HOST_A", "text": "Next, the oyster methylation work.", "new_story": True},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ep.wav"
            render_script_wav(segments, out, providers, pause_for=speech.turn_pause)
            with wave.open(str(out), "rb") as w:
                expected = 3 * 240 + int(24000 * speech.ANSWER_PAUSE) + int(24000 * speech.STORY_PAUSE)
                self.assertEqual(w.getnframes(), expected)

    def test_ffmpeg_command_passes_metadata_as_args(self):
        cmd = ffmpeg_command(Path("a.wav"), Path("a.mp3"), {"title": "TWIF S01E01 - x; rm -rf /"})
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("title=TWIF S01E01 - x; rm -rf /", cmd)
        self.assertEqual(cmd[-1], "a.mp3")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.digest = root / "full-lab-digest-{}-7d.md".format(date.today().isoformat())
        self.digest.write_text("# Full Lab Digest — 2026-11-17 to 2026-11-23 (7 days)\n\nbody\n")
        self.state = root / "episodes.json"
        self.output = root / "output"
        patches = [
            patch.object(episodes, "STATE_FILE", self.state),
            patch.object(episodes.load_state, "__defaults__", (self.state,)),
            patch.object(episodes.save_state, "__defaults__", (self.state,)),
            patch.object(cli, "OUTPUT_DIR", self.output),
            patch.object(cli, "SCRIPT_DIR", root / "scripts"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv):
        args = cli.build_parser().parse_args(list(argv))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            commands = {"next": cli.cmd_next, "run": cli.cmd_run, "spanish": cli.cmd_spanish}
            self.code = commands[args.command](args) or 0
        return json.loads(buffer.getvalue())

    def test_next_reports_episode_one(self):
        report = self.run_cli("next", "--digest", str(self.digest))
        self.assertEqual(report["label"], "S10E01")
        self.assertNotIn("skip", report)

    def test_dry_run_writes_both_scripts_only(self):
        with patch.object(cli, "generate_script", return_value=validate_script(make_script())), \
             patch.object(cli, "adapt_to_spanish", return_value=spanish_script()) as adapt:
            report = self.run_cli("run", "--dry-run", "--digest", str(self.digest))
        self.assertEqual(report["title"], "TWIF S10E01 - Oysters Take the Heat")
        self.assertEqual(report["spanish"]["title"],
                         "TWIF S10E01 (Español) - Ostras a Toda Temperatura")
        self.assertEqual(adapt.call_args[0][1], "S10E01")
        self.assertTrue((self.output / "TWIF-S10E01.json").exists())
        self.assertTrue((self.output / "TWIF-S10E01-es.json").exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.code, 0)

    def test_no_spanish_skips_adaptation(self):
        with patch.object(cli, "generate_script", return_value=validate_script(make_script())), \
             patch.object(cli, "adapt_to_spanish") as adapt:
            report = self.run_cli("run", "--dry-run", "--no-spanish", "--digest", str(self.digest))
        adapt.assert_not_called()
        self.assertNotIn("spanish", report)

    def test_covered_digest_is_skipped(self):
        episodes.save_state({"season": 10, "episodes": [
            {"season": 10, "episode": 1, "digest": self.digest.name}]})
        report = self.run_cli("run", "--digest", str(self.digest))
        self.assertEqual(report["status"], "skipped")
        self.assertIn("S10E01", report["skip"])

    def test_stale_digest_is_skipped_unless_allowed(self):
        old = self.digest.with_name("full-lab-digest-{}-7d.md".format(
            (date.today() - timedelta(days=20)).isoformat()))
        old.write_text(self.digest.read_text())
        self.assertIn("skip", self.run_cli("next", "--digest", str(old)))
        self.assertNotIn("skip", self.run_cli("next", "--digest", str(old), "--allow-stale"))

    def _fakes(self, commands):
        def fake_render(segments, output, providers, progress=None, **kw):
            with wave.open(str(output), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x00\x00" * 24000 * 60 * 12)
            return len(segments)

        def fake_run_json(command):
            commands.append(command)
            spanish = "-es" in Path(command[2]).name
            if command[1].endswith("upload_media.py"):
                return {"status": "uploaded",
                        "url": "https://x/twif-es.mp3" if spanish else "https://x/twif.mp3"}
            return {"status": "published live", "post_status": "publish",
                    "url": "https://genefish.wordpress.com/" + ("es" if spanish else "en"),
                    "post_id": 43 if spanish else 42}

        return fake_render, fake_run_json

    def test_full_run_publishes_english_and_spanish(self):
        commands = []
        fake_render, fake_run_json = self._fakes(commands)
        with patch.object(cli, "generate_script", return_value=validate_script(make_script())), \
             patch.object(cli, "adapt_to_spanish", return_value=spanish_script()), \
             patch("text_to_speech.providers.create_provider", return_value=Tone()) as provider, \
             patch("podcast.render.render_script_wav", side_effect=fake_render), \
             patch("podcast.render.encode_mp3") as encode, \
             patch.object(cli, "_run_json", side_effect=fake_run_json):
            report = self.run_cli("run", "--digest", str(self.digest))

        self.assertEqual(self.code, 0)
        self.assertEqual(report["post_id"], 42)
        self.assertEqual(report["minutes"], 12.0)
        self.assertEqual(report["spanish"]["post_id"], 43)
        # Both uploads first, then the English post, then the Spanish post.
        self.assertEqual([Path(c[1]).name for c in commands],
                         ["upload_media.py", "upload_media.py",
                          "publish_digest.py", "publish_digest.py"])
        en_post, es_post = commands[2], commands[3]
        self.assertEqual(en_post[en_post.index("--category") + 1], "podcast")
        en_md = Path(en_post[2]).read_text()
        self.assertIn("**Spanish edition (en español):** <https://x/twif-es.mp3>", en_md)
        # The English audio stays the post's first (feed enclosure) audio.
        self.assertLess(en_md.index("https://x/twif.mp3"), en_md.index("https://x/twif-es.mp3"))
        self.assertEqual(es_post[es_post.index("--category") + 1], "podcast-es")
        self.assertEqual(es_post[es_post.index("--status") + 1], "publish")
        self.assertIn('[audio mp3="https://x/twif.mp3"]', en_md)
        es_md = Path(es_post[2]).read_text()
        self.assertTrue(es_md.startswith("# TWIF S10E01 (Español) - Ostras a Toda Temperatura"))
        self.assertIn('[audio mp3="https://x/twif-es.mp3"]', es_md)
        self.assertIn("Episodio original en inglés: <https://genefish.wordpress.com/en>", es_md)
        self.assertEqual([c.kwargs["language"] for c in provider.call_args_list], ["a", "e"])
        self.assertEqual(provider.call_args_list[1].kwargs["voice"], "ef_dora")
        self.assertEqual(encode.call_args_list[1][0][2]["language"], "spa")
        archived = Path(self.tmp.name) / "scripts"
        self.assertEqual(sorted(p.name for p in archived.iterdir()),
                         ["TWIF-S10E01-es.json", "TWIF-S10E01.json"])
        recorded = json.loads(self.state.read_text())["episodes"]
        self.assertEqual(recorded[0]["episode"], 1)
        self.assertEqual(recorded[0]["post_url"], "https://genefish.wordpress.com/en")
        self.assertEqual(recorded[0]["spanish"]["post_url"], "https://genefish.wordpress.com/es")
        self.assertEqual(self.run_cli("next", "--digest", str(self.digest))["skip"][-7:], "S10E01.")

    def test_spanish_failure_keeps_english_and_exits_2(self):
        commands = []
        fake_render, fake_run_json = self._fakes(commands)
        with patch.object(cli, "generate_script", return_value=validate_script(make_script())), \
             patch.object(cli, "adapt_to_spanish", side_effect=ScriptError("refused")), \
             patch("text_to_speech.providers.create_provider", return_value=Tone()), \
             patch("podcast.render.render_script_wav", side_effect=fake_render), \
             patch("podcast.render.encode_mp3"), \
             patch.object(cli, "_run_json", side_effect=fake_run_json):
            report = self.run_cli("run", "--digest", str(self.digest))
        self.assertEqual(self.code, 2)
        self.assertEqual(report["spanish"], {"error": "refused"})
        recorded = json.loads(self.state.read_text())["episodes"][0]
        self.assertEqual(recorded["post_id"], 42)
        self.assertNotIn("spanish", recorded)
        self.assertEqual(len(commands), 2)
        self.assertNotIn("Spanish edition", Path(commands[1][2]).read_text())

    def test_spanish_audio_failure_still_posts_english_without_link(self):
        commands = []
        fake_render, fake_run_json = self._fakes(commands)

        def render(segments, output, providers, progress=None, **kw):
            if output.name.endswith("-es.wav"):
                raise RuntimeError("Kokoro synthesis failed: no Spanish voice")
            return fake_render(segments, output, providers)

        with patch.object(cli, "generate_script", return_value=validate_script(make_script())), \
             patch.object(cli, "adapt_to_spanish", return_value=spanish_script()), \
             patch("text_to_speech.providers.create_provider", return_value=Tone()), \
             patch("podcast.render.render_script_wav", side_effect=render), \
             patch("podcast.render.encode_mp3"), \
             patch.object(cli, "_run_json", side_effect=fake_run_json):
            report = self.run_cli("run", "--digest", str(self.digest))
        self.assertEqual(self.code, 2)
        self.assertIn("no Spanish voice", report["spanish"]["error"])
        self.assertEqual(report["post_id"], 42)
        self.assertEqual([Path(c[1]).name for c in commands],
                         ["upload_media.py", "publish_digest.py"])
        self.assertNotIn("Spanish edition", Path(commands[1][2]).read_text())

    def test_spanish_command_remakes_latest_episode(self):
        episodes.save_state({"season": 10, "episodes": [
            {"season": 10, "episode": 1, "digest": "missing.md", "post_url": "https://en/1"}]})
        english = Path(self.tmp.name) / "scripts" / "TWIF-S10E01.json"
        english.parent.mkdir(parents=True)
        english.write_text(json.dumps(make_script()))
        commands = []
        fake_render, fake_run_json = self._fakes(commands)
        with patch.object(cli, "adapt_to_spanish", return_value=spanish_script()), \
             patch("text_to_speech.providers.create_provider", return_value=Tone()), \
             patch("podcast.render.render_script_wav", side_effect=fake_render), \
             patch("podcast.render.encode_mp3"), \
             patch.object(cli, "_run_json", side_effect=fake_run_json):
            report = self.run_cli("spanish")
        self.assertEqual(report["label"], "S10E01")
        self.assertIn("<https://en/1>", Path(commands[1][2]).read_text())
        recorded = json.loads(self.state.read_text())["episodes"][0]
        self.assertEqual(recorded["spanish"]["post_id"], 43)

    def test_spanish_command_needs_english_script(self):
        episodes.save_state({"season": 10, "episodes": [{"season": 10, "episode": 1}]})
        with self.assertRaises(cli.PipelineError):
            self.run_cli("spanish")


if __name__ == "__main__":
    unittest.main()
