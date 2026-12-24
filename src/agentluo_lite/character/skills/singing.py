from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentluo_lite.infrastructure.models.client import ModelClient
from agentluo_lite.character.cognition.prompts import PromptLibrary
from agentluo_lite.character.cognition.reply_text import SingingSegment
from agentluo_lite.infrastructure.models.config import Endpoint, ModelConfigService
from agentluo_lite.infrastructure.storage.chat_db import ChatDB
from agentluo_lite.infrastructure.textutil import strip_code_fence

log = logging.getLogger(__name__)

_DIRECT_SING = re.compile(r"^[/／]唱\s*(.+)$")
_SINGING_HINT = re.compile(r"[唱歌曲]|[来点放听]\s*(?:一|1)?\s*首(?!饰)")
_NAMED_SING = re.compile(r"^(?:点歌|唱一首|唱首歌|唱)\s*[：: ]?\s*(.+)$")
_MIXED_REQUEST = re.compile(r"[，,。！？？；;\n\r]|算了|不用|别唱|不要唱|不唱|取消|先聊|不过|然后|但是|还是别|再聊")


@dataclass
class LyricLine:
    start_ms: int
    end_ms: int
    text: str


@dataclass
class SingingSelection:
    song_id: str
    title: str
    segment_id: str
    segment_name: str
    audio_path: str
    duration_ms: int
    lines: list[LyricLine] = field(default_factory=list)
    lyrics_text: str = ""
    expression: str = "sing"


@dataclass
class SingingPlan:
    segment: SingingSegment | None
    context: str
    kind: str = "no_sing"
    selection: SingingSelection | None = None


class SingingService:
    """固定只读曲库：可唱片段与歌曲知识分离；缺歌不学歌、不下载、不承诺。"""

    def __init__(self, resources_dir: Path, db: ChatDB, config: ModelConfigService, client: ModelClient, prompts: PromptLibrary) -> None:
        self.resources = Path(resources_dir)
        self.pack_dir = self.resources / "song_pack"
        self.db = db
        self.config = config
        self.client = client
        self.prompts = prompts
        self._catalog: dict[str, Any] | None = None
        self._knowledge: list[dict[str, Any]] | None = None

    def _load_catalog(self) -> dict[str, Any]:
        if self._catalog is not None:
            return self._catalog
        path = self.pack_dir / "catalog.json"
        if not path.is_file():
            self._catalog = {"songs": [], "missing": True}
            return self._catalog
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._catalog = data if isinstance(data, dict) else {"songs": []}
        except (OSError, ValueError):
            self._catalog = {"songs": []}
        return self._catalog

    def _load_knowledge(self) -> list[dict[str, Any]]:
        if self._knowledge is not None:
            return self._knowledge
        path = self.pack_dir / "knowledge.json"
        if not path.is_file():
            self._knowledge = []
            return self._knowledge
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._knowledge = data if isinstance(data, list) else []
        except (OSError, ValueError):
            self._knowledge = []
        return self._knowledge

    def reload(self) -> None:
        self._catalog = None
        self._knowledge = None

    def songs(self) -> list[dict[str, Any]]:
        return [s for s in self._load_catalog().get("songs", []) if isinstance(s, dict)]

    def catalog_view(self) -> dict[str, Any]:
        songs = []
        for song in self.songs():
            songs.append(
                {
                    "song_id": song.get("song_id"),
                    "title": song.get("title"),
                    "aliases": song.get("aliases") or [],
                    "emotion_tags": song.get("emotion_tags") or [],
                    "segments": [
                        {"segment_id": seg.get("segment_id"), "description": seg.get("description"), "duration_ms": seg.get("duration_ms")}
                        for seg in song.get("segments") or []
                    ],
                }
            )
        return {"songs": songs, "packaged": bool(self.songs()), "knowledge_count": len(self._load_knowledge())}

    def _resolve_audio(self, rel_path: str) -> Path | None:
        if not rel_path:
            return None
        target = (self.pack_dir / rel_path).resolve()
        root = self.pack_dir.resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        return target if target.is_file() else None

    def _recently_sung(self) -> list[str]:
        raw = self.db.get_kv("singing_recent", "[]")
        try:
            value = json.loads(raw)
            return [str(v) for v in value] if isinstance(value, list) else []
        except ValueError:
            return []

    def _remember_sung(self, song_id: str, segment_id: str) -> None:
        recent = self._recently_sung()
        key = f"{song_id}:{segment_id}"
        recent = [v for v in recent if v != key] + [key]
        self.db.set_kv("singing_recent", json.dumps(recent[-8:], ensure_ascii=False))

    def _pick_segment(self, song: dict[str, Any], segment_id: str | None = None) -> dict[str, Any] | None:
        segments = [s for s in song.get("segments") or [] if isinstance(s, dict)]
        if not segments:
            return None
        if segment_id:
            for seg in segments:
                if seg.get("segment_id") == segment_id:
                    return seg
            return None
        recent = self._recently_sung()
        ordered = sorted(segments, key=lambda s: next((i for i, v in enumerate(reversed(recent)) if v == f"{song.get('song_id')}:{s.get('segment_id')}"), 999))
        return ordered[0]

    def _build_selection(self, song: dict[str, Any], segment: dict[str, Any]) -> SingingSelection | None:
        audio = self._resolve_audio(str(segment.get("audio_rel_path") or ""))
        if audio is None:
            return None
        lines = []
        for line in segment.get("lines") or []:
            if not isinstance(line, dict) or not str(line.get("text") or "").strip():
                continue
            try:
                start_ms, end_ms = int(line.get("start_ms") or 0), int(line.get("end_ms") or 0)
            except (TypeError, ValueError):
                continue
            lines.append(LyricLine(max(0, start_ms), max(start_ms, end_ms), str(line["text"]).strip()))
        return SingingSelection(
            song_id=str(song.get("song_id") or ""),
            title=str(song.get("title") or song.get("song_id") or ""),
            segment_id=str(segment.get("segment_id") or ""),
            segment_name=str(segment.get("description") or segment.get("segment_id") or "唱段"),
            audio_path=str(audio),
            duration_ms=int(segment.get("duration_ms") or 0),
            lines=lines,
            lyrics_text="\n".join(line.text for line in lines),
        )

    def _match_song_exact(self, name: str) -> dict[str, Any] | None:
        query = (name or "").strip().strip("《》").strip()
        if not query:
            return None
        lowered = query.casefold()
        for song in self.songs():
            names = [str(song.get("song_id") or ""), str(song.get("title") or ""), *[str(a) for a in song.get("aliases") or []]]
            if any(candidate.strip().casefold() == lowered for candidate in names if candidate):
                return song
        return None

    def _matches_knowledge_only(self, name: str) -> bool:
        query = (name or "").strip().strip("《》").strip()
        if not query:
            return False
        lowered = query.casefold()
        for entry in self._load_knowledge():
            names = [str(entry.get("name") or ""), *[str(a) for a in entry.get("aliases") or []]]
            if any(candidate.strip().casefold() == lowered for candidate in names if candidate):
                return True
        return False

    def knowledge_context(self, text: str) -> str:
        """固定歌曲知识：命中歌名时提供简介/歌词摘录（不代表能唱）。"""
        lowered = (text or "").lower()
        hits: list[dict[str, Any]] = []
        for entry in self._load_knowledge():
            names = [str(entry.get("name") or ""), *[str(a) for a in entry.get("aliases") or []]]
            if any(name and len(name) >= 2 and name.lower() in lowered for name in names):
                hits.append(entry)
            if len(hits) >= 2:
                break
        if not hits:
            return ""
        parts = []
        for entry in hits:
            intro = str(entry.get("intro") or "")[:400]
            lyrics = str(entry.get("lyrics") or "")[:300]
            parts.append(f"《{entry.get('name')}》简介：{intro}" + (f"\n歌词节选：{lyrics}" if lyrics else ""))
        return "【固定歌曲资料（仅供参考，不代表能唱）】\n" + "\n\n".join(parts)

    async def prepare(self, user_text: str, *, endpoint: Endpoint | None = None) -> SingingPlan | None:
        text = (user_text or "").strip()
        if not text:
            return None
        songs = self.songs()
        direct = _DIRECT_SING.match(text)
        named = _NAMED_SING.match(text)
        if direct:
            name = direct.group(1).strip()
            song = self._match_song_exact(name)
            if song is not None:
                return self._explicit_plan(song)
            if not _MIXED_REQUEST.search(name):
                return self._no_match_plan(name)
            # /唱 后带多意图或取消时交给功能模型，避免把整句当歌名直接拒绝/开唱
        elif named:
            name = named.group(1).strip()
            song = self._match_song_exact(name)
            if song is not None:
                return self._explicit_plan(song)
            # 只有明确点名的已知歌名（曲库外或仅有资料）可直接诚实拒绝；
            # 其余自然说法交给功能模型判断意图，避免把“开心的歌”“吧”当歌名。
            if not songs or self._matches_knowledge_only(name):
                return self._no_match_plan(name)
        if not _SINGING_HINT.search(text):
            return None
        if not songs:
            return SingingPlan(None, json.dumps({"kind": "no_sing", "capability_catalog": [], "note": "固定可唱曲库为空，不能演唱任何歌曲，也不要承诺学习或下载。"}, ensure_ascii=False), kind="no_sing")
        endpoint = endpoint or self.config.endpoint("function")
        if not endpoint.ready:
            return None
        catalog = self._catalog_payload(songs)
        planning_context = json.dumps(
            {"user_input": text, "catalog": catalog, "recently_sung": self._recently_sung()},
            ensure_ascii=False,
        )
        try:
            prompt = self.prompts.render("singing_selection_agentluo", planning_context=planning_context)
            answer = await self.client.chat(
                "function", [{"role": "user", "content": prompt}], json_mode=True, temperature=0.2, max_tokens=300,
                endpoint=endpoint,
            )
            data = json.loads(strip_code_fence(answer))
        except Exception as exc:  # noqa: BLE001
            log.info("点歌判断失败：%s", type(exc).__name__)
            return None
        if not isinstance(data, dict) or not isinstance(data.get("kind"), str):
            return None
        kind = data["kind"]
        if kind == "sing":
            song_id = data.get("song_id")
            segment_id = data.get("segment_id")
            song = next((s for s in songs if isinstance(song_id, str) and s.get("song_id") == song_id), None)
            if song is None:
                return SingingPlan(None, "曲库里没有匹配的歌曲，请如实说明当前不能唱，不承诺学习、下载或以后补唱。", kind="no_match")
            segment = self._pick_segment(song, segment_id) if isinstance(segment_id, str) and segment_id else None
            selection = self._build_selection(song, segment) if segment else None
            if selection is None:
                return SingingPlan(None, "所选唱段未通过核验，当前不能播放，请如实说明，不承诺学习、下载或以后补唱。", kind="no_match")
            return self._plan_for(selection)
        if kind == "clarify":
            name = data.get("song_name")
            context = f"需要向用户确认想听的歌曲版本：{name}。" if name else "需要向用户确认想听什么歌。"
            return SingingPlan(None, json.dumps({"kind": "clarify", "song_name": name, "note": context}, ensure_ascii=False), kind="clarify")
        if kind == "no_match":
            return SingingPlan(None, "固定曲库没有可唱的匹配歌曲，请如实说明当前不能唱，不承诺学习、下载或以后补唱。", kind="no_match")
        if kind == "no_sing":
            return SingingPlan(
                None,
                json.dumps({"kind": "no_sing", "capability_catalog": [{"song_id": s.get("song_id"), "title": s.get("title"), "emotion_tags": s.get("emotion_tags") or []} for s in songs], "note": "本轮不播放歌曲；如果用户询问会唱什么，只能依据 capability_catalog 回答。"}, ensure_ascii=False),
                kind="no_sing",
            )
        return None

    def _catalog_payload(self, songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "song_id": song.get("song_id"),
                "title": song.get("title"),
                "aliases": song.get("aliases") or [],
                "emotion_tags": song.get("emotion_tags") or [],
                "segments": [
                    {"segment_id": seg.get("segment_id"), "description": seg.get("description")}
                    for seg in song.get("segments") or []
                ],
            }
            for song in songs
        ]

    def _explicit_plan(self, song: dict[str, Any]) -> SingingPlan:
        segment = self._pick_segment(song)
        selection = self._build_selection(song, segment) if segment else None
        if selection is None:
            return SingingPlan(None, "这首歌曲库资源校验未通过，当前不能演唱，请如实说明，不承诺学习、下载或以后补唱。", kind="no_match")
        return self._plan_for(selection)

    @staticmethod
    def _no_match_plan(name: str) -> SingingPlan:
        return SingingPlan(
            None,
            f"用户点了《{name}》，但固定曲库里没有可唱资源。请如实说明现在不能唱，不承诺学习、下载或以后补唱。",
            kind="no_match",
        )

    def _plan_for(self, selection: SingingSelection) -> SingingPlan:
        segment = SingingSegment(
            song_id=selection.song_id,
            title=selection.title,
            segment_name=selection.segment_name,
            lyrics=selection.lyrics_text,
            song_lines=tuple(line.text for line in selection.lines),
            audio_path=selection.audio_path,
            start_ms=0,
            end_ms=selection.duration_ms,
        )
        context = json.dumps(
            {"kind": "sing", "song_id": selection.song_id, "title": selection.title, "segment": selection.segment_name},
            ensure_ascii=False,
        )
        return SingingPlan(segment, context, kind="sing", selection=selection)

    def record_played(self, selection: SingingSelection) -> None:
        self._remember_sung(selection.song_id, selection.segment_id)
