#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拾词 Wordleaf · 本地服务（仅依赖 Python 标准库）

流程：
  墨墨开放 API「今日学习单词」→ 按所选数量（默认 40，可自选 10–80）与当天首次反馈分类（忘记 / 模糊 / 认识 / 未反馈，可多选）随机抽取 → AI 模型（本地 Basalt 或 DeepSeek API）分段生成所选难度的英语短文与逐段翻译
  → 校验全部目标词出现 → AI 模型一次性预翻译全文所有单词 → 保存文章与词库

启动：python server.py [--port 8765] [--no-browser]
可选环境变量：WORDLEAF_DATA_DIR（数据目录）、WORDLEAF_MOMO_BASE（墨墨 API 根地址）
"""

from __future__ import annotations

import argparse
import copy
import html
import json
import os
import random
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("WORDLEAF_DATA_DIR", str(APP_DIR / "data"))).resolve()
INDEX_FILE = APP_DIR / "index.html"
SETTINGS_FILE = DATA_DIR / "settings.json"
ARTICLES_FILE = DATA_DIR / "articles.json"
ARCHIVE_FILE = DATA_DIR / "archive.json"
FAVORITES_FILE = DATA_DIR / "favorites.json"
PROGRESS_FILE = DATA_DIR / "progress.json"

MOMO_BASE = os.environ.get("WORDLEAF_MOMO_BASE", "https://open.maimemo.com/open").rstrip("/")
CN_TZ = timezone(timedelta(hours=8))
APP_VERSION = "1.9.0"
WORD_COUNT_MIN = 10
WORD_COUNT_MAX = 80
WORD_COUNT_DEFAULT = 40
WORD_COUNT_PRESETS = [20, 30, 40, 50, 60, 80]
MAX_ACTIVE_ARTICLES = 80
MAX_ARCHIVED_ARTICLES = 200
# 墨墨「当天第一次反馈」（StudyTodayItem.first_response / StudyResponse 枚举）在本地的归类：
#   FORGET→忘记；VAGUE→模糊；FAMILIAR、WELL_FAMILIAR→认识（熟知并入认识）；
#   其余（未学习/暂无反馈/CANCEL_WELL_FAMILIAR 等）→未反馈。
WORD_CATEGORIES = {
    "forget": {"label": "忘记", "desc": "当天第一次反馈为忘记（FORGET）"},
    "vague": {"label": "模糊", "desc": "当天第一次反馈为模糊（VAGUE）"},
    "familiar": {"label": "认识", "desc": "当天第一次反馈为认识或熟知（FAMILIAR / WELL_FAMILIAR）"},
    "unrated": {"label": "未反馈", "desc": "今天尚未学习、暂无首次反馈或为其他情况"},
}
WORD_CATEGORY_KEYS = ["forget", "vague", "familiar", "unrated"]
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_BASALT_BASE = "http://127.0.0.1:8084/v1"
DEFAULT_BASALT_MODEL = "qwen4-35b-a3b-stq-2.750bpw"
DEFAULT_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"

DEFAULT_SETTINGS = {
    "momo_token": "",
    "ai_provider": "basalt",
    "basalt_base": DEFAULT_BASALT_BASE,
    "basalt_model": DEFAULT_BASALT_MODEL,
    "basalt_key": os.environ.get("BASALT_API_KEY", "sk-local") or "",
    "deepseek_base": DEFAULT_DEEPSEEK_BASE,
    "deepseek_model": DEFAULT_DEEPSEEK_MODEL,
    "deepseek_key": os.environ.get("DEEPSEEK_API_KEY", "") or "",
    "topic": "auto",
    "length": "standard",
    "difficulty": "cet4",
    "genre": "story",
    "word_count": 40,
    "word_categories": [],
    "model_tier": "balanced",
    "model_tiers": {"fast": {"write": "", "dict": ""}, "balanced": {"write": "", "dict": ""}, "quality": {"write": "", "dict": ""}},
    "font_size": 20,
    "lang_mode": "both",
    "speech_rate": 1.0,
    "click_word_speak": True,
    "voice_uri": "",
}

PRE_CET4_KEYS = ("easy", "simple", "normal", "hard")
DIFFICULTIES = {
    "easy": {"label": "四级之下 · 容易", "label_en": "Pre-CET-4 Easy (CEFR A1–A2)",
             "desc": "入门：超短简单句与日常基础词，句式最轻松"},
    "simple": {"label": "四级之下 · 简单", "label_en": "Pre-CET-4 Simple (CEFR A2–B1)",
               "desc": "基础：短句为主，少量基础连词，词汇常见"},
    "normal": {"label": "四级之下 · 正常", "label_en": "Pre-CET-4 Normal (CEFR B1)",
               "desc": "中等：清晰长短句结合，基础从句与常见搭配"},
    "hard": {"label": "四级之下 · 困难", "label_en": "Pre-CET-4 Hard (CEFR B1+)",
             "desc": "拔高：接近四级，较多从句、被动与丰富表达"},
    "cet4": {"label": "四级", "label_en": "CET-4", "desc": "词汇约 3500–4500，长短句交错、逻辑清晰，贴近四级真题"},
    "cet6": {"label": "六级", "label_en": "CET-6", "desc": "词汇约 5500–6000，加入更丰富的句式与高阶表达"},
    "ielts": {"label": "雅思 6.5", "label_en": "IELTS 6.5", "desc": "自然当代英语，复杂句与地道搭配，偏学术表达"},
}
DIFFICULTY_KEYS = list(DIFFICULTIES.keys())

GENRES = {
    "story": {"label": "记叙故事", "desc": "有情节、人物与转折的小故事（默认）"},
    "dialogue": {"label": "对话体", "desc": "以两个人物之间的自然对话推进全文"},
    "letter": {"label": "书信体", "desc": "完整书信或邮件，含称呼、正文与落款"},
    "news": {"label": "新闻特写", "desc": "导语、细节、引语与背景，轻新闻写法"},
    "exam": {"label": "真题阅读风", "desc": "说明/议论文：现象或研究开场、证据推进、审慎结论，按所选难度贴近真题阅读"},
}
GENRE_KEYS = list(GENRES.keys())

MODEL_TIERS = {
    "fast": {"label": "快速", "desc": "更轻快的模型组合，适合日常快速成文"},
    "balanced": {"label": "均衡", "desc": "默认档位，写作与预翻译兼顾质量与速度"},
    "quality": {"label": "高质量", "desc": "更充分的表达与润色，适合精读与收藏"},
}
MODEL_TIER_KEYS = list(MODEL_TIERS.keys())

AI_PROVIDERS = {
    "basalt": {
        "label": "本地 Basalt",
        "desc": "本机 OpenAI 兼容接口（默认 http://127.0.0.1:8084/v1），完全离线运行",
        "default_base": DEFAULT_BASALT_BASE,
        "default_model": DEFAULT_BASALT_MODEL,
        "needs_key": False,
        "models": [],
        "generator": "Basalt 本地生成",
    },
    "deepseek": {
        "label": "DeepSeek API",
        "desc": "DeepSeek 官方 API（https://api.deepseek.com/v1），需要填写 API Key",
        "default_base": DEFAULT_DEEPSEEK_BASE,
        "default_model": DEFAULT_DEEPSEEK_MODEL,
        "needs_key": True,
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "generator": "DeepSeek API 生成",
    },
}
AI_PROVIDER_KEYS = ["basalt", "deepseek"]
FATAL_MODEL_CODES = (
    "basalt_network", "basalt_http", "basalt_bad_json",
    "deepseek_network", "deepseek_http", "deepseek_bad_json",
)


def is_pre_cet4(difficulty: str | None) -> bool:
    """是否属于「四级之下」的基础难度档。"""
    return difficulty in PRE_CET4_KEYS


def exam_style_terms(difficulty: str | None = None) -> tuple[str, str]:
    """返回「真题阅读风」在指定难度下应使用的考试名称与阅读题型名称。"""
    dkey = difficulty if difficulty in DIFFICULTIES else "cet4"
    if dkey in PRE_CET4_KEYS:
        return "Pre-CET-4", "graded reading comprehension"
    if dkey == "cet6":
        return "CET-6", "CET-6 reading comprehension"
    if dkey == "ielts":
        return "IELTS 6.5", "IELTS Academic Reading"
    return "CET-4", "CET-4 仔细阅读"


def normalize_model_tiers(raw) -> dict:
    """规范化三档模型配置；空字符串表示跟随默认模型。"""
    out = {k: {"write": "", "dict": ""} for k in MODEL_TIER_KEYS}
    if not isinstance(raw, dict):
        return out
    for k in MODEL_TIER_KEYS:
        v = raw.get(k)
        if isinstance(v, str):
            out[k]["write"] = str(v).strip()[:160]
        elif isinstance(v, dict):
            out[k]["write"] = str(v.get("write") or "").strip()[:160]
            out[k]["dict"] = str(v.get("dict") or "").strip()[:160]
    return out


def normalize_ai_provider(v) -> str:
    return v if v in AI_PROVIDER_KEYS else "basalt"


def ai_provider_key(settings: dict) -> str:
    if not isinstance(settings, dict):
        return "basalt"
    return normalize_ai_provider(settings.get("ai_provider"))


def ai_profile(settings: dict) -> dict:
    """返回当前 AI 服务商生效的地址、模型与 Key；支持 _active_model 临时覆盖模型名。"""
    provider = ai_provider_key(settings)
    meta = AI_PROVIDERS[provider]
    if provider == "deepseek":
        base = str(settings.get("deepseek_base") or "").strip() or meta["default_base"]
        model = str(settings.get("deepseek_model") or "").strip() or meta["default_model"]
        key = str(settings.get("deepseek_key") or "").strip()
        model_key, key_key = "deepseek_model", "deepseek_key"
    else:
        base = str(settings.get("basalt_base") or "").strip() or meta["default_base"]
        model = str(settings.get("basalt_model") or "").strip() or meta["default_model"]
        key = str(settings.get("basalt_key") or "").strip()
        model_key, key_key = "basalt_model", "basalt_key"
    active_model = str(settings.get("_active_model") or "").strip()
    if active_model:
        model = active_model
    return {
        "provider": provider,
        "provider_label": meta["label"],
        "base": base,
        "model": model,
        "key": key,
        "needs_key": bool(meta["needs_key"]),
        "model_key": model_key,
        "key_key": key_key,
    }


def settings_with_model(settings: dict, model: str) -> dict:
    """复制设置并临时覆盖当前服务商的生效模型（不写回磁盘）。"""
    out = dict(settings)
    out["_active_model"] = str(model or "").strip()
    return out


def ai_provider_payload() -> list[dict]:
    return [
        {
            "id": k, "label": v["label"], "desc": v["desc"],
            "default_base": v["default_base"], "default_model": v["default_model"],
            "needs_key": v["needs_key"], "models": list(v["models"]),
        }
        for k, v in AI_PROVIDERS.items()
    ]


def resolve_models(settings: dict, tier_key: str | None = None) -> dict:
    """返回某个档位最终生效的写作模型与预翻译模型（模型名属于当前 AI 服务商）。"""
    prof = ai_profile(settings)
    base_model = prof["model"] or str(DEFAULT_SETTINGS["basalt_model"])
    tiers = normalize_model_tiers(settings.get("model_tiers"))
    tier = tier_key if tier_key in MODEL_TIERS else (settings.get("model_tier") if settings.get("model_tier") in MODEL_TIERS else "balanced")
    cfg = tiers.get(tier) or {"write": "", "dict": ""}
    write_model = cfg.get("write") or base_model
    dict_model = cfg.get("dict") or write_model
    return {
        "tier": tier,
        "tier_label": MODEL_TIERS[tier]["label"],
        "provider": prof["provider"],
        "write_model": write_model,
        "dict_model": dict_model,
        "base_model": base_model,
    }

TOPICS = {
    "auto": {
        "label": "不限主题",
        "prompt": "不限主题：请从校园、社区、旅行、图书馆、家庭、科技小店、志愿活动等日常场景中，挑一个最适合这些词、有画面感的具体情境",
    },
    "campus": {"label": "校园成长", "prompt": "校园成长：大学校园里的学习、友谊、社团、竞赛或一次小小转变"},
    "story": {"label": "人物故事", "prompt": "人物故事：围绕一个普通人一次具体而微小的决定或改变"},
    "tech": {"label": "科技与生活", "prompt": "科技与生活：数字工具、人工智能或小发明如何悄悄改变日常"},
    "society": {"label": "社会观察", "prompt": "社会观察：社区、志愿活动、公共空间或代际沟通"},
    "nature": {"label": "自然与健康", "prompt": "自然与健康：一次户外经历、生活习惯或对环境的观察"},
}
TOPIC_LABELS = {k: v["label"] for k, v in TOPICS.items()}

LENGTHS = {
    "short": {"label": "精读", "desc": "4 段 · 约 290 词", "paragraphs": 4, "per": (66, 78), "sent": (4, 5)},
    "standard": {"label": "标准", "desc": "5 段 · 约 340 词", "paragraphs": 5, "per": (60, 72), "sent": (4, 4)},
    "long": {"label": "深度", "desc": "6 段 · 约 390 词", "paragraphs": 6, "per": (58, 70), "sent": (4, 4)},
}


def clamp_word_count(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = WORD_COUNT_DEFAULT
    return max(WORD_COUNT_MIN, min(WORD_COUNT_MAX, n))


def resolve_length(length_key: str, word_count: int) -> dict:
    """按所选词数调整段数与每段长度：每段最多约 10 个目标词，正文随词数自然加长。"""
    base = LENGTHS.get(length_key) or LENGTHS["standard"]
    wc = clamp_word_count(word_count)
    base_p = int(base["paragraphs"])
    p = max(base_p, (wc + 9) // 10)
    p = max(1, min(8, p))
    scale = max(0.75, min(1.6, wc / 40.0))
    factor = scale * base_p / p
    rnd = lambda x: int(x + 0.5)
    lo = max(42, rnd(base["per"][0] * factor))
    hi = max(lo + 8, rnd(base["per"][1] * factor))
    s_lo, s_hi = base["sent"]
    if hi >= 84:
        s_hi = max(s_hi, 5)
    avg = max(50, rnd(((lo + hi) / 2.0) * p / 10.0) * 10)
    return {
        "label": base["label"],
        "paragraphs": p,
        "per": (lo, hi),
        "sent": (s_lo, s_hi),
        "desc": f"{p} 段 · 约 {avg} 词",
        "base_paragraphs": base_p,
    }


def momo_category(first_response) -> str:
    """把墨墨今日单词的 first_response 映射为本地分类键。"""
    val = first_response
    if isinstance(val, dict):
        val = val.get("response") or val.get("value") or val.get("name") or val.get("type") or ""
    s = str(val or "").strip().upper()
    if s in ("FORGET", "忘记"):
        return "forget"
    if s in ("VAGUE", "模糊"):
        return "vague"
    if s in ("FAMILIAR", "WELL_FAMILIAR", "认识", "熟知", "熟识"):
        return "familiar"
    return "unrated"


def normalize_word_categories(raw) -> list:
    """规范化分类多选；空列表/全部四类都表示「全部」。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    picked = set()
    for x in raw:
        k = str(x or "").strip().lower()
        if k == "all":
            return []
        if k in WORD_CATEGORIES:
            picked.add(k)
    out = [k for k in WORD_CATEGORY_KEYS if k in picked]
    if len(out) == len(WORD_CATEGORY_KEYS):
        return []
    return out


def word_categories_label(cats) -> str:
    return "+".join(WORD_CATEGORIES[k]["label"] for k in normalize_word_categories(cats))


def count_word_categories(items) -> dict:
    counts = {k: 0 for k in WORD_CATEGORY_KEYS}
    for it in items:
        k = it.get("category")
        if k not in counts:
            k = momo_category(it.get("first_response"))
        counts[k] += 1
    return counts


def word_category_payload(counts: dict) -> list:
    return [{"id": k, "label": WORD_CATEGORIES[k]["label"], "count": int(counts.get(k, 0))} for k in WORD_CATEGORY_KEYS]

# 演示词库：全部为四级高频词。未配置墨墨 Token 时按所选数量随机抽取（最多 80 个）。
DEMO_WORDS = [
    "absorb", "academic", "access", "accompany", "achieve", "adapt", "admire", "advantage",
    "alternative", "ambitious", "analyze", "ancient", "announce", "anxiety", "appreciate",
    "approach", "arrange", "assess", "assume", "attitude", "available", "aware", "balance",
    "benefit", "campus", "career", "challenge", "community", "concentrate", "concern",
    "confident", "consider", "contribute", "curious", "determine", "efficient", "emotion",
    "encourage", "environment", "establish", "evidence", "expand", "familiar", "focus",
    "generous", "guarantee", "identify", "imagine", "improve", "independent", "influence",
    "inspire", "involve", "maintain", "motivate", "observe", "opportunity", "participate",
    "positive", "potential", "practical", "predict", "priority", "promote", "pursue",
    "recognize", "recommend", "reflect", "regular", "remind", "require", "respond", "reveal",
    "reward", "satisfy", "schedule", "significant", "solution", "strategy", "struggle",
    "succeed", "support", "survey", "talent", "tendency", "tolerate", "transfer", "transform",
    "unique", "volunteer", "abandon", "ability", "absolute", "accept", "accurate", "adjust",
    "afford", "appeal", "apply", "appropriate", "approve", "argue", "attach", "attempt",
    "attract", "avoid", "behavior", "capable", "capture", "celebrate", "circumstance", "combine",
]

_lock = threading.RLock()
_basalt_cache = {"ts": 0.0, "key": "", "data": None}

WORD_RE = re.compile(r"[A-Za-z]+(?:['’\-][A-Za-z]+)*")
SINGLE_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'\-]{0,40}$")

# 不规则动词变化（原形 → 过去式/过去分词），用于目标词覆盖识别
IRREGULAR_FORMS = {
    "be": "am is are was were been being", "become": "became become", "begin": "began begun",
    "break": "broke broken", "bring": "brought", "build": "built", "buy": "bought",
    "catch": "caught", "choose": "chose chosen", "come": "came", "cost": "cost",
    "cut": "cut cutting", "deal": "dealt", "do": "does did done", "draw": "drew drawn",
    "drink": "drank drunk", "drive": "drove driven", "eat": "ate eaten", "fall": "fell fallen",
    "feel": "felt", "fight": "fought", "find": "found", "fly": "flew flown flies",
    "forget": "forgot forgotten", "get": "got gotten", "give": "gave given",
    "go": "went gone goes", "grow": "grew grown", "have": "has had", "hear": "heard",
    "hold": "held", "keep": "kept", "know": "knew known", "lead": "led", "leave": "left",
    "lend": "lent", "let": "let letting", "lie": "lay lain lying", "lose": "lost",
    "make": "made", "mean": "meant", "meet": "met", "pay": "paid", "put": "put putting",
    "read": "read", "ride": "rode ridden", "ring": "rang rung", "rise": "rose risen",
    "run": "ran running", "say": "said", "see": "saw seen", "sell": "sold", "send": "sent",
    "set": "set setting", "shake": "shook shaken", "shine": "shone", "shoot": "shot",
    "show": "showed shown", "shut": "shut shutting", "sing": "sang sung", "sit": "sat sitting",
    "sleep": "slept", "speak": "spoke spoken", "spend": "spent", "stand": "stood",
    "steal": "stole stolen", "stick": "stuck", "strike": "struck", "sweep": "swept",
    "swim": "swam swum swimming", "take": "took taken", "teach": "taught", "tear": "tore torn",
    "tell": "told", "think": "thought", "throw": "threw thrown", "understand": "understood",
    "wake": "woke woken", "wear": "wore worn", "win": "won winning", "write": "wrote written",
    "feed": "fed", "flee": "fled", "hang": "hung", "hide": "hid hidden", "hurt": "hurt",
    "lay": "laid", "light": "lit", "quit": "quit quitting", "seek": "sought", "spread": "spread",
    "beat": "beat beaten", "bite": "bit bitten", "blow": "blew blown", "burn": "burnt burned",
}
FUNCTION_WORDS = {
    "the", "a", "an", "to", "of", "in", "on", "at", "by", "for", "with", "from", "and", "or", "but",
    "so", "as", "is", "am", "are", "was", "were", "be", "been", "being", "it", "its", "he", "she",
    "we", "they", "you", "i", "my", "your", "his", "her", "our", "their", "this", "that", "these",
    "those", "not", "no", "yes", "do", "does", "did", "have", "has", "had", "will", "would", "can",
    "could", "may", "might", "shall", "should", "must", "if", "than", "then", "when", "while", "where",
    "who", "whom", "whose", "which", "what", "how", "why", "all", "any", "each", "every", "both",
    "some", "such", "only", "also", "very", "too", "more", "most", "less", "least", "up", "out", "off",
    "over", "under", "again", "into", "about", "there", "here", "one", "two", "three",
}


# ───────────────────────────── 基础工具 ─────────────────────────────

class ApiError(Exception):
    def __init__(self, message, status=400, hint="", code="api_error", extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.hint = hint
        self.code = code
        self.extra = extra or {}


class GenerationError(ApiError):
    def __init__(self, message, hint="", code="generation_error"):
        super().__init__(message, 502, hint, code)


class ClientGone(Exception):
    pass


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def iso_now() -> str:
    return now_cn().isoformat(timespec="seconds")


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def clean_text(s, limit: int = 0) -> str:
    s = html.unescape(str(s or ""))
    s = s.replace("\u200b", "").replace("\ufeff", "")
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] if limit else s


def norm_key(token: str) -> str:
    return str(token or "").replace("’", "'").strip().lower()


def word_tokens(text: str) -> list[str]:
    return [norm_key(m.group(0)) for m in WORD_RE.finditer(text or "")]


def count_en_words(text: str) -> int:
    return len(WORD_RE.findall(text or ""))


def split_words(words, p: int):
    n = len(words)
    base, rem = divmod(n, p)
    out, start = [], 0
    for i in range(p):
        size = base + (1 if i < rem else 0)
        out.append(words[start:start + size])
        start += size
    return out


def _is_cvc(part: str) -> bool:
    return bool(re.search(r"[^aeiou][aeiou][^aeiouwxy]$", part))


def target_forms(word: str) -> set[str]:
    """目标词在正文中可能出现的自然屈折形式（含原形）。只做屈折变化，不做派生词。"""
    w = norm_key(word)
    forms = {w}
    if len(w) < 3 or w in FUNCTION_WORDS or "-" in w or "'" in w:
        return forms
    for f in IRREGULAR_FORMS.get(w, "").split():
        forms.add(f)
    # 名词复数 / 动词第三人称单数
    if w.endswith("y") and len(w) > 2 and w[-2] not in "aeiou":
        forms.add(w[:-1] + "ies")
    elif w.endswith(("s", "x", "z", "ch", "sh", "o")):
        forms.add(w + "es")
    else:
        forms.add(w + "s")
    # 过去式 / 现在分词
    if w.endswith("e"):
        forms.add(w + "d")
        forms.add(w[:-1] + "ing")
    else:
        forms.add(w + "ed")
        forms.add(w + "ing")
        if w.endswith("y") and w[-2] not in "aeiou":
            forms.add(w[:-1] + "ied")
        if _is_cvc(w):
            forms.add(w + w[-1] + "ed")
            forms.add(w + w[-1] + "ing")
    # 形容词/副词常见变化
    if w.endswith("y") and w[-2] not in "aeiou":
        forms.update({w[:-1] + "ier", w[:-1] + "iest", w[:-1] + "ily"})
    elif w.endswith("e"):
        forms.update({w + "r", w + "st", w + "ly"})
    else:
        forms.update({w + "er", w + "est", w + "ly"})
    return forms


def build_target_form_map(targets) -> tuple[dict, dict]:
    """返回 (surface_form -> base_target, base_target -> forms)。"""
    forms_map, surface_map = {}, {}
    for t in targets:
        base = norm_key(t)
        fs = target_forms(t)
        forms_map[base] = fs
        for f in fs:
            surface_map.setdefault(f, base)
    return surface_map, forms_map


def covered_words(assigned, text):
    """检查 assigned 目标词是否在 text 中出现（精确形式或自然屈折形式）。"""
    toks = set(word_tokens(text))
    hits, missing = [], []
    for w in assigned:
        (hits if target_forms(w) & toks else missing).append(w)
    return hits, missing


def add_usage(total: dict, usage: dict):
    if not isinstance(usage, dict):
        return
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        try:
            total[k] = int(total.get(k, 0)) + int(usage.get(k) or 0)
        except (TypeError, ValueError):
            pass


def new_usage() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


# ───────────────────────────── 设置 ─────────────────────────────

def get_settings() -> dict:
    with _lock:
        raw = load_json(SETTINGS_FILE, {})
        s = copy.deepcopy(DEFAULT_SETTINGS)
        if isinstance(raw, dict):
            for k in DEFAULT_SETTINGS:
                if k in raw:
                    s[k] = raw[k]
        return s


def normalize_tags(raw, max_n: int = 6, max_len: int = 14) -> list[str]:
    """规范化标签列表：支持数组或逗号/分号分隔字符串；去重、限长、最多 6 个。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = re.split(r"[,，;；\n]+", raw)
    if not isinstance(raw, (list, tuple, set)):
        return []
    out, seen = [], set()
    for x in raw:
        s = clean_text(x, 80).lstrip("#").strip()
        s = re.sub(r"\s+", " ", s)[:max_len]
        if not s:
            continue
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= max_n:
            break
    return out


def public_settings(s: dict) -> dict:
    token = str(s.get("momo_token") or "").strip()
    key = str(s.get("basalt_key") or "")
    deepseek_key = str(s.get("deepseek_key") or "")
    tier = s.get("model_tier") if s.get("model_tier") in MODEL_TIERS else "balanced"
    return {
        "ai_provider": ai_provider_key(s),
        "basalt_base": s["basalt_base"],
        "basalt_model": s["basalt_model"],
        "deepseek_base": str(s.get("deepseek_base") or DEFAULT_SETTINGS["deepseek_base"]),
        "deepseek_model": str(s.get("deepseek_model") or DEFAULT_SETTINGS["deepseek_model"]),
        "topic": s["topic"] if s["topic"] in TOPICS else "auto",
        "length": s["length"] if s["length"] in LENGTHS else "standard",
        "difficulty": s["difficulty"] if s.get("difficulty") in DIFFICULTIES else "cet4",
        "genre": s["genre"] if s.get("genre") in GENRES else "story",
        "word_count": clamp_word_count(s.get("word_count")),
        "word_categories": normalize_word_categories(s.get("word_categories")),
        "model_tier": tier,
        "model_tiers": normalize_model_tiers(s.get("model_tiers")),
        "font_size": int(s["font_size"]),
        "lang_mode": s["lang_mode"] if s["lang_mode"] in ("both", "en", "cn") else "both",
        "speech_rate": float(s["speech_rate"]),
        "click_word_speak": bool(s.get("click_word_speak", True)),
        "voice_uri": str(s.get("voice_uri") or ""),
        "has_token": bool(token),
        "token_tail": token[-4:] if len(token) >= 4 else ("••••" if token else ""),
        "has_basalt_key": bool(key),
        "has_deepseek_key": bool(deepseek_key),
    }


def normalize_base_url(v: str, default: str | None = None, label: str = "AI 服务",
                       code: str = "bad_ai_url") -> str:
    v = str(v or "").strip().rstrip("/")
    if not v:
        return default or DEFAULT_SETTINGS["basalt_base"]
    if not re.match(r"^https?://", v, re.I):
        raise ApiError(f"{label} 地址需要以 http:// 或 https:// 开头", 400, code=code)
    if not re.search(r"/v\d+(?:/|$)", v):
        v += "/v1"
    return v


def update_settings(body: dict) -> dict:
    s = get_settings()
    old_provider = ai_provider_key(s)
    if isinstance(body.get("momo_token"), str) and body["momo_token"].strip():
        s["momo_token"] = body["momo_token"].strip()
    if body.get("clear_momo_token"):
        s["momo_token"] = ""
    if "ai_provider" in body and body["ai_provider"] in AI_PROVIDERS:
        s["ai_provider"] = body["ai_provider"]
    if "basalt_base" in body and str(body["basalt_base"]).strip():
        s["basalt_base"] = normalize_base_url(body["basalt_base"], default=DEFAULT_SETTINGS["basalt_base"],
                                               label="Basalt", code="bad_basalt_url")
    if "basalt_model" in body:
        s["basalt_model"] = str(body["basalt_model"] or "").strip() or DEFAULT_SETTINGS["basalt_model"]
    if "basalt_key" in body and str(body["basalt_key"]).strip():
        s["basalt_key"] = str(body["basalt_key"]).strip()
    if body.get("clear_basalt_key"):
        s["basalt_key"] = ""
    if "deepseek_base" in body:
        s["deepseek_base"] = normalize_base_url(body["deepseek_base"], default=DEFAULT_SETTINGS["deepseek_base"],
                                                 label="DeepSeek API", code="bad_deepseek_url")
    if "deepseek_model" in body:
        s["deepseek_model"] = str(body["deepseek_model"] or "").strip() or DEFAULT_SETTINGS["deepseek_model"]
    if "deepseek_key" in body and str(body["deepseek_key"]).strip():
        s["deepseek_key"] = str(body["deepseek_key"]).strip()
    if body.get("clear_deepseek_key"):
        s["deepseek_key"] = ""
    if "topic" in body and body["topic"] in TOPICS:
        s["topic"] = body["topic"]
    if "length" in body and body["length"] in LENGTHS:
        s["length"] = body["length"]
    if "difficulty" in body and body["difficulty"] in DIFFICULTIES:
        s["difficulty"] = body["difficulty"]
    if "genre" in body and body["genre"] in GENRES:
        s["genre"] = body["genre"]
    if "word_count" in body:
        s["word_count"] = clamp_word_count(body["word_count"])
    if "word_categories" in body:
        s["word_categories"] = normalize_word_categories(body["word_categories"])
    if "model_tier" in body and body["model_tier"] in MODEL_TIERS:
        s["model_tier"] = body["model_tier"]
    if "model_tiers" in body and isinstance(body["model_tiers"], dict):
        merged = normalize_model_tiers(s.get("model_tiers"))
        patch = normalize_model_tiers(body["model_tiers"])
        for k in MODEL_TIER_KEYS:
            src = body["model_tiers"].get(k)
            if k in body["model_tiers"]:
                if isinstance(src, dict):
                    if "write" in src:
                        merged[k]["write"] = patch[k]["write"]
                    if "dict" in src:
                        merged[k]["dict"] = patch[k]["dict"]
                elif isinstance(src, str):
                    merged[k]["write"] = patch[k]["write"]
        s["model_tiers"] = merged
    if ai_provider_key(s) != old_provider and "model_tiers" not in body:
        # 模型分档里存的是具体服务商的模型名，切换服务商时清空以免把 Basalt 模型名发给 DeepSeek（反之亦然）
        s["model_tiers"] = normalize_model_tiers(None)
    if "font_size" in body:
        try:
            s["font_size"] = max(17, min(26, int(body["font_size"])))
        except (TypeError, ValueError):
            pass
    if "lang_mode" in body and body["lang_mode"] in ("both", "en", "cn"):
        s["lang_mode"] = body["lang_mode"]
    if "speech_rate" in body:
        try:
            s["speech_rate"] = round(max(0.6, min(1.5, float(body["speech_rate"]))), 2)
        except (TypeError, ValueError):
            pass
    if "click_word_speak" in body:
        v = body["click_word_speak"]
        if isinstance(v, bool):
            s["click_word_speak"] = v
        elif isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "on", "false", "0", "no", "off"):
            s["click_word_speak"] = v.strip().lower() in ("true", "1", "yes", "on")
    if "voice_uri" in body:
        s["voice_uri"] = str(body["voice_uri"] or "")[:300]
    with _lock:
        save_json(SETTINGS_FILE, s)
    return s


# ───────────────────────────── 墨墨开放 API ─────────────────────────────

def momo_error_text(status: int, raw: str) -> str:
    msg = ""
    try:
        j = json.loads(raw)
        if isinstance(j, dict):
            errs = j.get("errors") or j.get("error") or j.get("message")
            if isinstance(errs, list):
                parts = []
                for e in errs[:3]:
                    if isinstance(e, dict):
                        parts.append(str(e.get("message") or e.get("detail") or e.get("code") or e))
                    else:
                        parts.append(str(e))
                msg = "；".join(p for p in parts if p)
            elif isinstance(errs, dict):
                msg = str(errs.get("message") or errs.get("detail") or errs)
            elif errs:
                msg = str(errs)
    except Exception:
        pass
    if not msg:
        msg = clean_text(raw, 180)
    if status in (401, 403):
        return f"墨墨 Token 无效或已过期（HTTP {status}）" + (f"：{msg}" if msg else "")
    return f"墨墨 API 返回 HTTP {status}" + (f"：{msg}" if msg else "")


def momo_call(method: str, path: str, body, token: str, timeout: int = 25):
    token = str(token or "").strip()
    if not token:
        raise ApiError("还没有配置墨墨 Token", 400, hint="请到设置页粘贴墨墨开放 API Token。", code="momo_no_token")
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Wordleaf/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(MOMO_BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        text = momo_error_text(e.code, raw)
        hint = ("请检查 Token 是否正确、是否在墨墨 App 内重新复制。" if e.code in (401, 403)
                else "请稍后重试；频繁失败可检查墨墨 App 内的同步状态。")
        raise ApiError(text, 502, hint=hint, code="momo_error")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ApiError(f"无法连接墨墨开放 API：{reason}", 502, hint="请检查网络连接后重试。", code="momo_network")
    try:
        j = json.loads(raw)
    except ValueError:
        raise ApiError("墨墨 API 返回了无法解析的内容", 502, hint="请稍后重试。", code="momo_bad_json")
    if isinstance(j, dict):
        if j.get("success") is False or j.get("errors") or (j.get("error") and not j.get("today_items") and not j.get("progress")):
            raise ApiError(momo_error_text(status, raw), 502, hint="请检查墨墨 Token 或稍后重试。", code="momo_error")
    return j if isinstance(j, dict) else {}


def _unwrap(j: dict, key: str):
    if key in j:
        return j[key]
    d = j.get("data")
    if isinstance(d, dict) and key in d:
        return d[key]
    return None


def momo_probe(token: str) -> dict:
    items, seen, skipped = [], set(), 0
    raw = momo_call("POST", "/api/v1/memo/study/get_today_items", {"limit": 1000}, token)
    raw_items = _unwrap(raw, "today_items") or []
    if not isinstance(raw_items, list):
        raw_items = []
    for it in raw_items:
        if not isinstance(it, dict):
            skipped += 1
            continue
        sp = re.sub(r"\s+", " ", str(it.get("voc_spelling") or "").replace("’", "'").strip())
        if not sp or not SINGLE_WORD_RE.match(sp):
            skipped += 1
            continue
        low = norm_key(sp)
        if low in seen:
            continue
        seen.add(low)
        first_response = it.get("first_response")
        if isinstance(first_response, (dict, list)):
            first_response = str(first_response)[:80]
        items.append({
            "spelling": sp if sp == "I" else low,
            "voc_id": str(it.get("voc_id") or ""),
            "is_new": bool(it.get("is_new")),
            "is_finished": bool(it.get("is_finished")),
            "order": it.get("order"),
            "first_response": first_response if isinstance(first_response, str) else None,
            "category": momo_category(first_response),
        })
    progress = None
    try:
        pj = momo_call("POST", "/api/v1/memo/study/get_study_progress", {}, token, timeout=15)
        p = _unwrap(pj, "progress")
        if isinstance(p, dict):
            progress = {
                "finished": int(p.get("finished") or 0),
                "total": int(p.get("total") or 0),
                "study_time": int(p.get("study_time") or 0),
            }
    except ApiError:
        progress = None
    return {"items": items, "progress": progress, "raw_count": len(raw_items), "skipped": skipped,
            "category_counts": count_word_categories(items)}


def demo_pool():
    return [
        {"spelling": w.lower(), "voc_id": "", "is_new": False, "is_finished": False, "order": i + 1,
         "first_response": None, "category": ""}
        for i, w in enumerate(DEMO_WORDS)
    ]


def sample_words(count: int = WORD_COUNT_DEFAULT, force_demo: bool = False, categories=None) -> dict:
    count = clamp_word_count(count)
    selected = normalize_word_categories(categories)
    token = get_settings().get("momo_token", "").strip()
    rng = random.SystemRandom()
    if token and not force_demo:
        data = momo_probe(token)
        items = data["items"]
        if not items:
            raise ApiError(
                "墨墨今天还没有可用的学习单词",
                409,
                hint="先在墨墨 App 里打开今天的学习并开启自动同步（并完成部分反馈）再回来同步；也可以先用演示词库体验。",
                code="momo_empty",
                extra={"demo_available": True},
            )
        counts = data.get("category_counts") or count_word_categories(items)
        pool = items if not selected else [it for it in items if it.get("category") in selected]
        scope_label = "墨墨今日单词" + (" · " + word_categories_label(selected) if selected else "")
        chosen = rng.sample(pool, min(count, len(pool)))
        msg = ""
        if not selected:
            if len(chosen) < count:
                msg = f"今天共有 {len(pool)} 个可用的单个单词，已全部抽取（少于所选的 {count} 个）。"
            if data.get("skipped") and msg:
                msg += f" 另有 {data['skipped']} 条词组或重复项未参与抽样。"
        else:
            scope_txt = word_categories_label(selected)
            if not pool:
                msg = f"所选分类（{scope_txt}）下今天没有可用单词，换一个分类或点「全部」。"
            elif len(chosen) < count:
                msg = f"所选分类（{scope_txt}）共有 {len(pool)} 个可用单词，已全部抽取（少于所选的 {count} 个）。"
        return {
            "source": "maimemo", "source_label": scope_label, "items": chosen,
            "count": len(chosen), "requested": count,
            "total_available": len(pool), "total_today": len(items),
            "categories": word_category_payload(counts), "selected_categories": selected,
            "progress": data.get("progress"), "skipped": data.get("skipped", 0),
            "message": msg, "fetched_at": iso_now(),
        }
    pool = demo_pool()
    chosen = rng.sample(pool, min(count, len(pool)))
    for i, it in enumerate(chosen):
        it["order"] = i + 1
    msg = "当前使用演示词库；到「设置」里填入墨墨 Token 后即可读取你每天背的单词，并按忘记 / 模糊 / 认识分类筛选。"
    if len(chosen) < count:
        msg = f"演示词库共有 {len(pool)} 个词，已全部抽取（少于所选的 {count} 个）。"
    return {
        "source": "demo", "source_label": "演示词库", "items": chosen, "count": len(chosen),
        "requested": count, "total_available": len(pool), "total_today": None,
        "categories": None, "selected_categories": [],
        "progress": None, "message": msg, "fetched_at": iso_now(),
    }


# ───────────────────────────── AI 模型（本地 Basalt / DeepSeek API） ─────────────────────────────

def basalt_root(settings: dict) -> str:
    base = ai_profile(settings)["base"].rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def basalt_headers(settings: dict, has_body: bool = False) -> dict:
    h = {"Accept": "application/json", "User-Agent": "Wordleaf/1.0"}
    key = ai_profile(settings)["key"]
    if key:
        h["Authorization"] = f"Bearer {key}"
    if has_body:
        h["Content-Type"] = "application/json"
    return h


def _error_detail(raw: str) -> str:
    """从各家 API 的错误 JSON 中抽取可读的 message。"""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    try:
        j = json.loads(raw)
        if isinstance(j, dict):
            err = j.get("error")
            if isinstance(err, dict):
                for k in ("message", "msg", "detail", "code"):
                    if err.get(k):
                        return clean_text(str(err[k]), 240)
            elif isinstance(err, str) and err.strip():
                return clean_text(err, 240)
            for k in ("message", "msg", "detail"):
                if j.get(k):
                    return clean_text(str(j[k]), 240)
    except Exception:
        pass
    return clean_text(raw, 240)


def basalt_status(settings: dict, use_cache: bool = True) -> dict:
    prof = ai_profile(settings)
    provider = prof["provider"]
    base = prof["base"].rstrip("/")
    configured = prof["model"]
    key = f"{provider}|{base}|{prof['key']}|{configured}"
    now = time.time()
    if use_cache and _basalt_cache["data"] and _basalt_cache["key"] == key and now - _basalt_cache["ts"] < 5:
        return copy.deepcopy(_basalt_cache["data"])
    out = {
        "ok": False, "provider": provider, "provider_label": prof["provider_label"],
        "base_url": base, "configured_model": configured,
        "loaded_model": "", "model_ids": [], "message": "", "health_model": "", "latency_ms": None,
    }
    root = basalt_root(settings)

    if provider == "deepseek":
        if not prof["key"]:
            out["message"] = "请先填写 DeepSeek API Key（可在 platform.deepseek.com 申请），然后保存并测试连接"
            _basalt_cache.update({"ts": now, "key": key, "data": copy.deepcopy(out)})
            return out
        mj = None
        last_msg = ""
        t0 = time.time()
        for candidate in (base + "/models", root + "/models"):
            try:
                req = urllib.request.Request(candidate, headers=basalt_headers(settings))
                with DIRECT_OPENER.open(req, timeout=8) as r:
                    mj = json.loads(r.read().decode("utf-8", "replace"))
                out["latency_ms"] = int((time.time() - t0) * 1000)
                break
            except urllib.error.HTTPError as e:
                raw = ""
                try:
                    raw = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                detail = _error_detail(raw)
                last_msg = f"DeepSeek API 返回 HTTP {e.code}" + (f"：{detail}" if detail else "")
                if e.code in (401, 402, 403):
                    last_msg += "（请检查 API Key 是否正确、账户是否有余额）"
                    break
                if e.code != 404:
                    break
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                reason = getattr(e, "reason", e)
                last_msg = f"未连接到 DeepSeek API（{base}）：{reason}"
                break
            except Exception:
                last_msg = f"DeepSeek API 返回了无法解析的响应（{base}）"
                break
        if isinstance(mj, dict):
            ids = []
            for m in (mj.get("data") or mj.get("models") or []):
                if isinstance(m, dict) and m.get("id"):
                    ids.append(str(m["id"]))
            out["model_ids"] = ids
            out["loaded_model"] = configured if (not ids or configured in ids) else ids[0]
            out["health_model"] = configured
            out["ok"] = True
            if ids and configured not in ids:
                out["message"] = f"API 已连接，但模型列表里没有「{configured}」，可用模型：{', '.join(ids)}"
        else:
            out["message"] = last_msg or f"未连接到 DeepSeek API（{base}）"
        _basalt_cache.update({"ts": now, "key": key, "data": copy.deepcopy(out)})
        return out

    health = None
    t0 = time.time()
    try:
        req = urllib.request.Request(root + "/health", headers=basalt_headers(settings))
        with DIRECT_OPENER.open(req, timeout=2.5) as r:
            health = json.loads(r.read().decode("utf-8", "replace"))
            out["latency_ms"] = int((time.time() - t0) * 1000)
    except Exception:
        health = None
    try:
        req = urllib.request.Request(base + "/models", headers=basalt_headers(settings))
        with DIRECT_OPENER.open(req, timeout=2.5) as r:
            mj = json.loads(r.read().decode("utf-8", "replace"))
        ids = []
        for m in (mj.get("data") or mj.get("models") or []):
            if isinstance(m, dict) and m.get("id"):
                ids.append(str(m["id"]))
        out["model_ids"] = ids
        if ids:
            out["loaded_model"] = configured if configured in ids else ids[0]
    except Exception:
        pass
    if isinstance(health, dict):
        health_status = str(health.get("status", "")).lower()
        out["ok"] = health_status in ("ok", "ready", "healthy", "") and bool(health.get("loaded", True) or out["model_ids"])
        if health.get("model"):
            out["health_model"] = str(health.get("model"))
            if not out["loaded_model"]:
                out["loaded_model"] = out["health_model"]
        if health.get("loading"):
            out["message"] = "模型正在加载中，请稍候…"
        elif not out["ok"]:
            if health.get("loaded") is False:
                out["message"] = "Basalt 服务在线，但模型尚未加载"
            else:
                out["message"] = "Basalt 服务状态异常"
    elif out["model_ids"]:
        out["ok"] = True
    else:
        out["message"] = f"未连接到 Basalt（{root}），请先启动 Basalt 服务"
    _basalt_cache.update({"ts": now, "key": key, "data": copy.deepcopy(out)})
    return out


def _extract_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.I)
    try:
        parsed = json.loads(text)
    except ValueError:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise GenerationError("模型没有按要求返回 JSON，请重试。", code="bad_json")
        try:
            parsed = json.loads(m.group(0))
        except ValueError:
            raise GenerationError("模型返回的 JSON 无法解析，请重试。", code="bad_json")
    if not isinstance(parsed, dict):
        raise GenerationError("模型返回的 JSON 顶层不是对象，请重试。", code="bad_json")
    return parsed


def chat_json(settings: dict, messages, schema_name: str, schema: dict, max_tokens: int = 2200,
              temperature: float = 0.75, timeout: int = 240) -> tuple[dict, dict]:
    prof = ai_profile(settings)
    provider = prof["provider"]
    label = prof["provider_label"]
    base = prof["base"].rstrip("/")
    url = base + "/chat/completions"
    model = prof["model"] or "local"
    msgs = list(messages or [])
    body = {"model": model, "messages": msgs, "max_tokens": max_tokens}
    if provider == "deepseek":
        # DeepSeek: deepseek-chat 支持 JSON Object 模式；deepseek-reasoner 不支持 response_format / temperature，需省略
        if "reasoner" in model.lower():
            body.pop("temperature", None)
            joined = " ".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
            if "json" not in joined.lower():
                body["messages"] = msgs + [{"role": "user", "content": "请只返回一个合法的 JSON 对象，不要输出解释或 Markdown 代码块。"}]
        else:
            body["temperature"] = temperature
            body["response_format"] = {"type": "json_object"}
            joined = " ".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
            if "json" not in joined.lower():
                body["messages"] = msgs + [{"role": "user", "content": "请只返回一个合法的 JSON 对象（json），不要输出解释或 Markdown 代码块。"}]
    else:
        body.update({
            "temperature": temperature,
            "reasoning_effort": "none",
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
        })
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_err = None
    is_deepseek = provider == "deepseek"
    http_code = "deepseek_http" if is_deepseek else "basalt_http"
    net_code = "deepseek_network" if is_deepseek else "basalt_network"
    bad_json_code = "deepseek_bad_json" if is_deepseek else "basalt_bad_json"
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=basalt_headers(settings, True), method="POST")
        try:
            with DIRECT_OPENER.open(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
            j = json.loads(raw)
            try:
                choice = j["choices"][0]
                msg = choice.get("message") or {}
                text = msg.get("content") or ""
            except Exception:
                raise GenerationError(
                    f"{label} 返回的内容结构异常",
                    hint=("请确认 DeepSeek API 地址指向 https://api.deepseek.com/v1，且模型名正确。" if is_deepseek
                          else "请确认 Basalt 版本支持 /v1/chat/completions。"),
                )
            if not str(text).strip():
                raise GenerationError(f"{label} 返回了空内容，请重试。", code="empty_model_output")
            if choice.get("finish_reason") == "length":
                raise GenerationError(f"{label} 输出被截断，请重试。", code="truncated")
            parsed = _extract_json(str(text))
            return parsed, (j.get("usage") or {})
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            msg = _error_detail(raw) if is_deepseek else clean_text(raw, 260)
            last_err = GenerationError(
                f"{label} 返回 HTTP {e.code}" + (f"：{msg}" if msg else ""),
                hint=("请检查 DeepSeek API Key、账户余额以及模型名是否正确。" if is_deepseek
                      else "请检查 Basalt 是否已加载模型，以及设置里的模型名与地址是否正确。"),
                code=http_code,
            )
            if (e.code >= 500 or e.code in (408, 409, 429)) and attempt < 2:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise last_err
        except GenerationError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            last_err = GenerationError(
                f"无法连接{(' DeepSeek API' if is_deepseek else '本地 Basalt')}：{reason}",
                hint=(f"请检查本机网络，以及 DeepSeek API 地址 {base} 是否可访问。" if is_deepseek
                      else f"请确认 Basalt 正在运行，且地址 {base} 可访问。"),
                code=net_code,
            )
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise last_err
        except ValueError:
            raise GenerationError(f"{label} 返回了无法解析的响应，请重试。", code=bad_json_code)
    raise last_err or GenerationError(f"调用 {label} 失败")


# ───────────────────────────── 文章生成 ─────────────────────────────

PARA_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"en": {"type": "string"}, "cn": {"type": "string"}},
                "required": ["en", "cn"],
            },
        }
    },
    "required": ["sentences"],
}

GLOSSARY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "entries": {
            "type": "array",
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "word": {"type": "string"},
                    "phonetic": {"type": "string"},
                    "pos": {"type": "string"},
                    "meaning": {"type": "string"},
                    "context": {"type": "string"},
                    "forms": {"type": "string"},
                    "memory": {"type": "string"},
                },
                "required": ["word", "phonetic", "pos", "meaning", "context", "forms", "memory"],
            },
        }
    },
    "required": ["entries"],
}

def difficulty_of(settings: dict) -> str:
    v = settings.get("_difficulty")
    if v not in DIFFICULTIES:
        v = settings.get("difficulty")
    return v if v in DIFFICULTIES else "cet4"


def genre_of(settings: dict) -> str:
    v = settings.get("_genre")
    if v not in GENRES:
        v = settings.get("genre")
    return v if v in GENRES else "story"


def difficulty_rule(key: str) -> str:
    return {
        "easy": ("Pre-CET-4 easy level (CEFR A1–A2, below CET-4): clear, easy-to-follow English for early learners. "
                 "Use simple sentences, mostly with one main clause and short modifiers; keep to everyday vocabulary "
                 "(about the 1,000–1,500 most common English words) outside the target words. Use basic tenses "
                 "(simple present, simple past, simple future) and simple linking words (and, but, because, so, then). "
                 "Explain target words through concrete everyday situations rather than definitions; avoid idioms, "
                 "phrasal verbs, passive voice and complex clauses."),
        "simple": ("Pre-CET-4 simple level (CEFR A2–B1, below CET-4): clear, readable English easier than CET-4. "
                   "Use short-to-medium sentences, mostly one main clause, with basic connectors (and, but, so, because, "
                   "when, after); allow a simple relative clause only where it reads naturally. Keep vocabulary outside "
                   "the target words within common everyday and school words (about the 2,000 most common English words). "
                   "Use simple present, past, future and present perfect; avoid advanced idioms, dense noun phrases, "
                   "passive voice and nested clauses."),
        "normal": ("Pre-CET-4 normal level (CEFR B1, below CET-4): clear, natural English simpler than CET-4. "
                   "Mix short and medium-length sentences; use basic relative and adverbial clauses, simple passive "
                   "voice and familiar collocations where natural, without heavy nesting. Keep vocabulary outside the "
                   "target words within common everyday and school words (about 2,000–3,000 words). Use clear linking "
                   "words (because, however, for example, as a result) and keep every sentence easy to follow."),
        "hard": ("Pre-CET-4 hard level (CEFR B1+, just below CET-4): natural, varied English that prepares the reader "
                 "for CET-4 without reaching full CET-4 difficulty. Mix medium-length sentences with some longer ones; "
                 "allow relative and adverbial clauses, non-finite phrases, passive voice and familiar collocations. "
                 "Keep vocabulary outside the target words within common general English (about 3,000 words); avoid "
                 "obscure jargon, heavy nesting and advanced CET-4/CET-6 density."),
        "cet4": ("CET-4 level (about 3,500–4,500 words): clear, natural English at the level of an authentic "
                 "CET-4 reading passage. Mix medium-length complex sentences (relative clauses, adverbial clauses, "
                 "non-finite phrases, passive voice, appositives) with shorter sentences; use precise common "
                 "collocations and clear logical links (however, while, for example, as a result). Keep vocabulary "
                 "within CET-4 except the target words; avoid obscure jargon and heavily nested sentences."),
        "cet6": ("CET-6 level: richer vocabulary and more varied complex sentence structures "
                 "(relative clauses, participle phrases, concession clauses), while keeping every sentence clear "
                 "and readable; avoid obscure jargon unrelated to the target words."),
        "ielts": ("IELTS Band 6.5 level: natural, fluent contemporary English with varied complex structures, "
                  "precise collocations and clear logical linking; aim for an authentic IELTS-style passage "
                  "rather than simple classroom prose."),
    }.get(key, "CET-4 level: clear, natural English.")


def genre_rule(key: str, difficulty: str | None = None) -> str:
    exam_label, exam_reading = exam_style_terms(difficulty)
    dkey = difficulty if difficulty in DIFFICULTIES else "cet4"
    if is_pre_cet4(dkey):
        exam_language = ("Keep sentence structures and vocabulary within the requested difficulty. Use clear, simple "
                         "logical links (e.g. but, so, because, for example) and gentle hedging where natural "
                         "(may, might, suggest, according to), with clear pronoun reference (it, they, this).")
    else:
        exam_language = ("Use concrete details, hedging (may, might, could, suggest, according to) and logical signposts "
                         "(however, while, in contrast, for example, as a result). Vary sentence length; include "
                         "relative/adverbial clauses, non-finite phrases, passives and pronoun reference (it, they, "
                         "such practices).")
    return {
        "story": ("Genre: a short narrative story with 1–3 named characters, a concrete setting, a small complication "
                  "or discovery, a turning point and a modest resolution. Avoid vague essays or 'the importance of X'."),
        "dialogue": ("Genre: a natural dialogue between two named speakers (a third speaker at most). Build the whole "
                     "passage out of a flowing conversation, using straight quotes for spoken lines and brief narration "
                     "tags where helpful. Every paragraph must contain spoken lines; the conversation should develop a "
                     "situation, a small conflict or discovery, and end naturally."),
        "letter": ("Genre: a complete letter or email. Open with an appropriate salutation (e.g. 'Dear ...'), develop "
                   "one clear purpose with concrete details in a natural register, and close with a sign-off and "
                   "signature."),
        "news": ("Genre: a short human-interest news feature. The opening paragraph should work as a lead answering "
                 "who / what / where / when; later paragraphs add concrete details, a short quote or reaction, and a "
                 "brief closing context."),
        "exam": (f"Genre: an original {exam_label} exam-style reading passage (expository or argumentative, modeled on real "
                 f"{exam_reading} passages; do not copy real exam text). Tone: measured, informative, journalistic — like "
                 f"a mainstream-press article adapted for {exam_label} reading; no personal story, no fictional scenes, no lecturing. "
                 "Whole-passage shape: open with a concrete phenomenon, a recent finding, a common belief or a focused question; "
                 "develop ONE clear central idea with background, concrete evidence (a small study/survey, figures, "
                 "examples or an expert view) and a brief counterpoint or limitation; close with a cautious implication "
                 "or practical takeaway, not a slogan. "
                 + exam_language +
                 " Use plausible generic attributions (e.g. 'a recent survey of "
                 "800 students', 'a professor at a British university'); never attribute invented claims to real "
                 "people or publications. Never mention exams, questions or vocabulary."),
    }.get(key, "Genre: a short coherent passage.")


def genre_plan_requirement(key: str, difficulty: str | None = None) -> str:
    exam_label, _ = exam_style_terms(difficulty)
    dkey = difficulty if difficulty in DIFFICULTIES else "cet4"
    if is_pre_cet4(dkey):
        exam_topics = ("school life, daily habits, health, hobbies, family, friendship, technology in everyday life "
                       "or the local environment")
    else:
        exam_topics = ("education, health, environment, technology, work, consumer behavior, psychology or social trends")
    return {
        "story": ("Choose ONE specific, believable storyline with a clear arc: a concrete situation, a small complication "
                  "or discovery, a turning point, and a modest resolution. Keep the cast small (1–3 named people) and "
                  "the setting concrete so the story stays coherent when written in {p} paragraphs."),
        "dialogue": ("Plan ONE specific conversation between two named speakers: where they are, what triggers the talk, "
                     "how the conversation shifts, and how it ends. Keep the cast to 2 named speakers (at most 3); each "
                     "beat should describe what is said or what happens in that paragraph."),
        "letter": ("Plan ONE specific letter or email: who is writing to whom, the occasion and purpose, the key details "
                   "or examples in each paragraph, and how the writer closes."),
        "news": ("Plan ONE specific human-interest news feature: the event and people involved, the lead angle of the "
                 "opening paragraph, the details or quotes in the middle paragraphs, and a brief closing context."),
        "exam": (f"Plan ONE specific, reader-friendly {exam_label} exam-style topic ({exam_topics}). Build a clear arc across {{p}} paragraphs: an "
                 "engaging opening (phenomenon, recent finding, common belief or focused question); background and a "
                 "central claim; development with concrete evidence (a small study/survey, figures, examples or an "
                 "expert view) plus a brief counterpoint or limitation; and a cautious conclusion or practical takeaway. "
                 "Each beat must name that paragraph's rhetorical job and one concrete detail. No fictional story, no "
                 "direct dialogue (a short quoted remark is fine); avoid vague 'the importance of X' plans."),
    }.get(key, "Plan one specific passage.")


def genre_opening(key: str, difficulty: str | None = None) -> str:
    exam_label, _ = exam_style_terms(difficulty)
    dkey = difficulty if difficulty in DIFFICULTIES else "cet4"
    if is_pre_cet4(dkey):
        exam_opening = (
            "This is the OPENING paragraph: hook the reader like a natural Pre-CET-4 graded reading passage — begin "
            "with a concrete everyday phenomenon, a simple finding, a common belief or a focused question (e.g. a "
            "simple trend such as 'More students are ...', or a focused question such as 'Is ... a good idea? It "
            "depends on ...'), then narrow quickly to the passage's central focus. Give just enough context; never "
            "start with 'With the development of society/technology', a textbook definition, a fictional scene or a dialogue."
        )
    else:
        exam_opening = (
            f"This is the OPENING paragraph: hook the reader like an authentic {exam_label} reading passage — begin "
            "with a concrete phenomenon, a recent research finding, a common belief or a focused question (e.g. a "
            "concise finding such as 'New research suggests ...', a focused question such as 'Is ... a good idea? "
            "It depends on ...', or a concrete trend), then narrow quickly to the passage's central focus. Give "
            "just enough context; never start with 'With the development of society/technology', a textbook "
            "definition, a fictional scene or a dialogue."
        )
    return {
        "story": ("This is the OPENING paragraph: start with a concrete scene or a small action, not a definition or "
                  "a broad statement."),
        "dialogue": ("This is the OPENING paragraph: establish the scene in a brief way and begin the conversation "
                     "immediately, with natural spoken lines."),
        "letter": ("This is the OPENING paragraph: begin with the salutation on its own and open the letter naturally "
                   "in character, without a formal essay introduction."),
        "news": ("This is the OPENING paragraph: write a strong lead that answers who / what / where / when and makes "
                 "the reader want the details."),
        "exam": exam_opening,
    }.get(key, "This is the OPENING paragraph.")


def genre_ending(key: str) -> str:
    return {
        "story": ("This is the FINAL paragraph: end with a modest, reflective closing image that resolves the story. "
                  "No moral slogan, no 'In conclusion', and no summary of lessons."),
        "dialogue": ("This is the FINAL paragraph: bring the conversation to a natural close with a final spoken "
                     "exchange or brief closing line; no moral summary."),
        "letter": ("This is the FINAL paragraph: finish the body with a natural closing sentence and end with a "
                   "sign-off and signature (e.g. 'Yours, ...')."),
        "news": ("This is the FINAL paragraph: end with a brief closing context or forward-looking line; no moral "
                 "slogan and no 'In conclusion'."),
        "exam": ("This is the FINAL paragraph: close with a concise, measured conclusion — state the implication or "
                 "practical takeaway of the evidence, or note what remains open. No 'In conclusion', no moral slogan, "
                 "no rhetorical call to action, and do not simply repeat the opening."),
    }.get(key, "This is the FINAL paragraph.")


def writer_system(settings: dict) -> str:
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    if gkey == "exam":
        exam_label, _ = exam_style_terms(dkey)
        voice = (f"Write in the measured, informative register of a mainstream-press article adapted for {exam_label} "
                 "reading. ")
    else:
        voice = "Write natural, coherent prose with concrete details and a warm, unpretentious tone. "
    return (
        "You are an experienced English reading passage writer and a careful English-to-Chinese translator. "
        f"Write {DIFFICULTIES[dkey]['label_en']} level English in the following genre: {GENRES[gkey]['label']} ({gkey}). "
        + voice +
        "Always follow the requested JSON schema exactly. Do not output markdown, notes, or anything outside the JSON."
    )


SYSTEM_DICT = (
    "You are a precise bilingual (English-Chinese) learner's dictionary editor. "
    "You prepare glossary entries for a Chinese English learner. Always return JSON only and follow the schema exactly."
)


def plan_schema(p: int) -> dict:
    return {
        "type": "object", "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "title_cn": {"type": "string"},
            "premise": {"type": "string"},
            "beats": {"type": "array", "items": {"type": "string"}, "minItems": p, "maxItems": p},
        },
        "required": ["title", "title_cn", "premise", "beats"],
    }


def sentence_rule(ns: tuple[int, int]) -> str:
    lo, hi = ns
    return f"exactly {lo} sentences" if lo == hi else f"{lo} to {hi} sentences"


def generate_plan(settings: dict, chunks, topic: str, p: int, length_cfg: dict) -> dict:
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    tkey = topic if topic in TOPICS else "auto"
    if gkey == "exam" and tkey in ("auto", "story"):
        # 「真题阅读风」是非虚构说明/议论文，不能套用「人物故事」的虚构情节要求
        if is_pre_cet4(dkey):
            topic_text = ("不限主题：请从校园、日常生活、家庭、朋友、兴趣、运动、健康、旅行等基础常见话题中，"
                          f"挑一个最适合这些词、符合「{DIFFICULTIES[dkey]['label']}」难度、贴近入门英语阅读的具体议题")
        else:
            exam_topic_label = {"cet4": "四级", "cet6": "六级", "ielts": "雅思"}.get(dkey, "考试")
            topic_text = (f"不限主题：请从教育、健康与心理、环境、科技与生活、消费与职场、社会观察等{exam_topic_label}常考话题中，"
                          "挑一个最适合这些词、贴近真题阅读语境的具体议题")
    else:
        topic_text = TOPICS[tkey]["prompt"]
    all_words = [w for c in chunks for w in c]
    chunk_lines = "\n".join(
        f"- Paragraph {i + 1} should naturally accommodate: {', '.join(c)}" for i, c in enumerate(chunks)
    )
    total_lo = length_cfg["per"][0] * p
    total_hi = length_cfg["per"][1] * p
    dlabel_en = DIFFICULTIES[dkey]["label_en"]
    glabel = GENRES[gkey]["label"]
    plan_req = genre_plan_requirement(gkey, dkey).replace("{p}", str(p))
    user = f"""Plan ONE original {dlabel_en} English reading passage ({glabel}) that will later be written paragraph by paragraph.

Topic direction: {topic_text}
Difficulty requirements: {difficulty_rule(dkey)}
{genre_rule(gkey, dkey)}
Total length after writing: about {total_lo}–{total_hi} English words across exactly {p} paragraphs.
The passage MUST naturally accommodate ALL of these {len(all_words)} target words (each may appear in its exact form or a natural inflected form):
{", ".join(all_words)}

Target-word assignment by paragraph (your beats MUST make these words easy to weave in naturally):
{chunk_lines}

Requirements for the plan:
- {plan_req}
- The {p} beats must each describe the content of one paragraph, and each beat must fit the target words listed for that paragraph. Do NOT list target words inside the beats.
- title: 2–6 English words, specific and engaging, like a magazine headline, not generic (avoid "The Power of ...", "The Importance of ...").
- title_cn: a natural, elegant Chinese translation of the title.
- premise: one concise English sentence (at most 25 words) summarizing the passage.
- beats: exactly {p} strings, in order, each one concrete sentence.

Return JSON only."""
    msgs = [{"role": "system", "content": writer_system(settings)}, {"role": "user", "content": user}]
    plan, usage = chat_json(settings, msgs, "story_plan", plan_schema(p), max_tokens=max(1100, 520 + p * 150), temperature=0.9)
    fallback_title = "A Closer Look at Everyday Life" if gkey == "exam" else "A Small Turning Point"
    title = clean_text(plan.get("title") or "", 80) or fallback_title
    title_cn = clean_text(plan.get("title_cn") or "", 80)
    premise = clean_text(plan.get("premise") or "", 400)
    beats = plan.get("beats") if isinstance(plan.get("beats"), list) else []
    beats = [clean_text(b, 320) for b in beats if clean_text(b, 320)]
    while len(beats) < p:
        beats.append(f"Paragraph {len(beats) + 1}: continue the passage naturally.")
    beats = beats[:p]
    return {"title": title, "title_cn": title_cn, "premise": premise, "beats": beats, "usage": usage}


def build_context(paragraphs, max_paras: int = 2) -> str:
    if not paragraphs:
        return "(This is the opening paragraph; there is no previous text.)"
    tail = paragraphs[-max_paras:]
    start_no = len(paragraphs) - len(tail) + 1
    return "\n".join(
        f"Paragraph {start_no + i}: " + " ".join(s.get("en", "") for s in para.get("sentences", []))
        for i, para in enumerate(tail)
    )


def normalize_sentences(raw) -> list[dict]:
    out = []
    if isinstance(raw, dict):
        raw = raw.get("sentences")
    if not isinstance(raw, list):
        return out
    for it in raw:
        if not isinstance(it, dict):
            continue
        en = clean_text(it.get("en") or "")
        cn = clean_text(it.get("cn") or "")
        if en:
            out.append({"en": en, "cn": cn})
    return out


def make_paragraph_prompt(plan, p, k, chunk, length_cfg, prev_paras, settings=None):
    lo, hi = length_cfg["per"]
    ns = length_cfg["sent"]
    beat = plan["beats"][k]
    context = build_context(prev_paras)
    words_line = ", ".join(chunk) if chunk else "(none — advance the passage smoothly)"
    settings = settings or {}
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    dlabel = DIFFICULTIES[dkey]["label_en"]
    glabel = GENRES[gkey]["label"]
    if k == 0:
        position = genre_opening(gkey, dkey)
    else:
        position = ("The first sentence must connect smoothly to the end of the previous paragraph "
                    "(through the flow of ideas/events, not 'As mentioned above').")
    if k == p - 1:
        ending = genre_ending(gkey)
    else:
        ending = "The last sentence should naturally lead into the next stage of the passage."
    return f"""You are writing PARAGRAPH {k + 1} of {p} of a {dlabel} English passage ({glabel}).

Title: {plan['title']}
Premise: {plan['premise']}
Full outline (one sentence per paragraph):
{chr(10).join(f"{i + 1}. {b}" for i, b in enumerate(plan['beats']))}

Already written (for continuity; do NOT repeat these points or sentences):
{context}

What THIS paragraph must accomplish:
{beat}

Assigned target words for this paragraph ({len(chunk)} words):
{words_line}

Difficulty requirements: {difficulty_rule(dkey)}
Genre requirements: {genre_rule(gkey, dkey)}

Hard requirements:
1. LENGTH (hard limit): write {sentence_rule(ns)} in English, {lo}–{hi} English words in total. Do NOT exceed {hi} words — count the words before returning and cut filler if needed. {position}
2. EVERY assigned target word above must appear in this paragraph at least once, either in the exact form given or as a natural inflected form (plural/third-person -s/-es, past -ed, -ing, comparative, adverb -ly, or irregular forms). Prefer the exact form when it fits naturally. NEVER replace a target word with a synonym or a different derivative: for example, for "approve" use approve / approves / approved / approving (not "approval"); for "achieve" use achieve / achieves / achieved / achieving (not "achievement"). Never force an exact form into an ungrammatical or unnatural phrase — use a natural inflected form when it fits better (e.g. "are determined to", not "determine to").
3. Use each target word in a meaningful, easy-to-understand context that shows its meaning in the passage, with correct, idiomatic collocations — choose the word's most natural common partner and never invent awkward phrases just to force a word in. Weave the words into the content naturally — never list them, never write sentences that feel like dictionary examples stitched together, and never mention "target words" or "vocabulary". In exam style, carry target words inside claims, evidence or examples rather than isolated definitions.
4. Use each target word once (at most twice); spread target words through the paragraph and never list or cluster them unnaturally.
5. Follow the difficulty and genre requirements above: natural, coherent {dlabel} English in the requested genre ({glabel}). No markdown, no numbering, no title, no quotes around the whole paragraph.
6. For each English sentence, write its natural, faithful Chinese translation in "cn". The translation of each target word must match the meaning used in that sentence. Put one sentence pair per array item.
7. {ending}

Return JSON only with the schema {{"sentences":[{{"en":"...","cn":"..."}}]}}."""


def make_repair_prompt(plan, k, chunk, missing, current, length_cfg, prev_paras, settings=None):
    lo, hi = length_cfg["per"]
    ns = length_cfg["sent"]
    cur_json = json.dumps({"sentences": current}, ensure_ascii=False, indent=2)
    settings = settings or {}
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    dlabel, glabel = DIFFICULTIES[dkey]["label_en"], GENRES[gkey]["label"]
    return f"""A paragraph from a {dlabel} English passage ({glabel}) is missing required target words. Rewrite the WHOLE paragraph so that every missing word is included naturally, keeping the same genre and style.

Title: {plan['title']}
Premise: {plan['premise']}
Previous paragraphs (context only):
{build_context(prev_paras)}

Paragraph {k + 1} beat: {plan['beats'][k]}

All assigned target words for this paragraph: {", ".join(chunk) if chunk else "(none)"}
MISSING words that MUST all appear now: {", ".join(missing)}

Rules:
- Include EVERY missing target word in an exact or natural inflected form (for example: approve / approves / approved / approving; achieve / achieves / achieved / achieving; strategy / strategies). Do NOT substitute a different derivative such as "approval" or "achievement". Also keep the other assigned words where natural.
- Fix this by revising sentences or replacing/combining a sentence — keep the same facts, viewpoint, tense and genre. Do not tack on a list or a random unrelated sentence.
- HARD LENGTH LIMIT: write {sentence_rule(ns)} in English, {lo}–{hi} English words total (do not exceed {hi}). Give a natural Chinese translation for every sentence.
- Follow {dlabel} difficulty and the {glabel} genre requirements: {difficulty_rule(dkey)} {genre_rule(gkey, dkey)} Natural and coherent; no markdown, no notes.
- Return the full rewritten paragraph as JSON only: {{"sentences":[{{"en":"...","cn":"..."}}]}}.

Current paragraph:
{cur_json}"""


def make_patch_prompt(plan, k, chunk, missing, current, prev_paras, settings=None):
    settings = settings or {}
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    dlabel, glabel = DIFFICULTIES[dkey]["label_en"], GENRES[gkey]["label"]
    cur_text = " ".join(s["en"] for s in current)
    return f"""Continue the paragraph below with ONE OR TWO new natural English sentences that use EVERY missing target word in its exact form or a natural inflected form (never a different derivative).

Passage title: {plan['title']}
Paragraph {k + 1} beat: {plan['beats'][k]}
Previous paragraphs (context only):
{build_context(prev_paras)}

Current paragraph:
{cur_text}

Missing words that must all appear in your new sentences: {", ".join(missing)}
Other assigned words (keep if natural): {", ".join(w for w in chunk if w not in missing) or "(none)"}

Rules:
- Write 1–2 new sentences (about 16–32 English words) that continue the paragraph smoothly and fit the passage's facts, viewpoint, tense and genre.
- Use every missing word once in its exact or natural inflected form (e.g., approve / approves / approved / approving). Prefer the exact form when it fits naturally; never substitute a different derivative and never force an ungrammatical form. Make the meaning clear from the context.
- Follow the {dlabel} difficulty and the {glabel} genre requirements: {difficulty_rule(dkey)} {genre_rule(gkey, dkey)}
- Give a natural Chinese translation for each new sentence. No markdown, no notes.
- Return JSON only: {{"sentences":[{{"en":"...","cn":"..."}}]}}."""


def make_tighten_prompt(plan, k, chunk, cur, length_cfg, settings=None):
    lo, hi = length_cfg["per"]
    ns = length_cfg["sent"]
    wc = count_en_words(" ".join(s["en"] for s in cur))
    cur_json = json.dumps({"sentences": cur}, ensure_ascii=False, indent=2)
    settings = settings or {}
    dkey, gkey = difficulty_of(settings), genre_of(settings)
    dlabel, glabel = DIFFICULTIES[dkey]["label_en"], GENRES[gkey]["label"]
    return f"""Tighten this paragraph. It is currently {wc} English words, which is too long for the {dlabel} passage ({glabel}).

Title: {plan['title']}
Paragraph {k + 1} beat: {plan['beats'][k]}

Rewrite it to fit these hard limits:
- {sentence_rule(ns)} in English, {lo}–{hi} English words total. ABSOLUTE MAXIMUM: {hi} words — count the words before returning. Aim for about {hi - 3} words.
- Keep all assigned target words at least once, exact or in a natural inflected form: {", ".join(chunk) if chunk else "(none)"}.
- Keep the same facts, viewpoint, tense and order. Compress descriptions, remove filler, and combine short clauses instead of cutting important content.
- Keep {dlabel} level and the {glabel} genre, natural flow, and a faithful Chinese translation for every sentence.
- Return JSON only: {{"sentences":[{{"en":"...","cn":"..."}}]}}.

Current paragraph:
{cur_json}"""


def tighten_paragraph(settings, plan, k, chunk, sents, length_cfg, max_attempts=2):
    """段落超出目标词数时，让模型压缩到规定词数内；不丢失目标词才采纳。"""
    hi = length_cfg["per"][1]
    cur = sents
    usages, attempts = [], 0
    cur_wc = count_en_words(" ".join(s["en"] for s in cur))
    _, cur_miss = covered_words(chunk, " ".join(s["en"] for s in cur))
    # 允许 3 词计数容差，避免因中英文分词差异反复压缩
    while cur_wc > hi + 3 and attempts < max_attempts:
        attempts += 1
        user = make_tighten_prompt(plan, k, chunk, cur, length_cfg, settings)
        msgs = [{"role": "system", "content": writer_system(settings)}, {"role": "user", "content": user}]
        try:
            parsed, usage = chat_json(settings, msgs, "paragraph_tighten", PARA_SCHEMA,
                                      max_tokens=2200, temperature=0.4)
            usages.append(usage)
            cand = normalize_sentences(parsed)
        except GenerationError:
            break
        if not cand:
            break
        cand_wc = count_en_words(" ".join(s["en"] for s in cand))
        _, cand_miss = covered_words(chunk, " ".join(s["en"] for s in cand))
        if len(cand_miss) <= len(cur_miss) and cand_wc < cur_wc - 4:
            cur, cur_wc, cur_miss = cand, cand_wc, cand_miss
        elif cand_wc >= cur_wc - 4:
            # 没有明显变短，不再重复同温度尝试
            break
    return cur, attempts, usages


def generate_paragraph(settings, plan, p, k, chunk, length_cfg, prev_paras):
    user = make_paragraph_prompt(plan, p, k, chunk, length_cfg, prev_paras, settings)
    msgs = [{"role": "system", "content": writer_system(settings)}, {"role": "user", "content": user}]
    parsed, usage = chat_json(settings, msgs, "paragraph", PARA_SCHEMA, max_tokens=2400, temperature=0.72)
    sents = normalize_sentences(parsed)
    if not sents:
        raise GenerationError(f"第 {k + 1} 段生成结果为空，请重试。", code="empty_paragraph")
    return sents, usage


def _para_score(sents, chunk, length_cfg):
    text = " ".join(s["en"] for s in sents)
    wc = count_en_words(text)
    lo, hi = length_cfg["per"]
    _, miss = covered_words(chunk, text)
    span = length_cfg["sent"]
    in_range = 0 if lo <= wc <= hi else min(abs(wc - lo), abs(wc - hi))
    shape_bad = 0 if span[0] <= len(sents) <= span[1] + 1 else 1
    return (len(miss), in_range, shape_bad)


def repair_paragraph(settings, plan, k, chunk, sents, length_cfg, prev_paras, max_rounds=2):
    events, usages = [], []
    cur = sents
    _, missing = covered_words(chunk, " ".join(s["en"] for s in cur))
    rounds = 0
    while missing and rounds < max_rounds:
        rounds += 1
        ev = {"round": rounds, "before": list(missing)}
        user = make_repair_prompt(plan, k, chunk, missing, cur, length_cfg, prev_paras, settings)
        msgs = [{"role": "system", "content": writer_system(settings)}, {"role": "user", "content": user}]
        try:
            parsed, usage = chat_json(settings, msgs, "paragraph_repair", PARA_SCHEMA,
                                      max_tokens=2400, temperature=max(0.35, 0.62 - rounds * 0.1))
            usages.append(usage)
            cand = normalize_sentences(parsed)
            if not cand:
                ev["after"] = list(missing)
                events.append(ev)
                continue
            _, cand_missing = covered_words(chunk, " ".join(s["en"] for s in cand))
            ev["after"] = list(cand_missing)
            if _para_score(cand, chunk, length_cfg) < _para_score(cur, chunk, length_cfg):
                cur, missing = cand, cand_missing
            events.append(ev)
        except GenerationError as e:
            ev["error"] = e.message
            events.append(ev)
            break
    # 最后兜底：续写 1–2 句把仍缺的词补进去
    if missing:
        rounds += 1
        ev = {"round": rounds, "patch": True, "before": list(missing)}
        user = make_patch_prompt(plan, k, chunk, missing, cur, prev_paras, settings)
        msgs = [{"role": "system", "content": writer_system(settings)}, {"role": "user", "content": user}]
        try:
            parsed, usage = chat_json(settings, msgs, "paragraph_patch", PARA_SCHEMA, max_tokens=1000, temperature=0.4)
            usages.append(usage)
            extra = normalize_sentences(parsed)
            cand = cur + extra
            _, cand_missing = covered_words(chunk, " ".join(s["en"] for s in cand))
            ev["after"] = list(cand_missing)
            if len(cand_missing) < len(missing):
                cur, missing = cand, cand_missing
        except GenerationError as e:
            ev["error"] = e.message
        events.append(ev)
    return cur, rounds, usages, events


# ───────────────────────────── 全文预翻译 ─────────────────────────────

def collect_tokens(paragraphs, surface_map):
    """收集正文全部单词（按首次出现顺序），surface_map 为 目标词屈折形式 → 目标原形。"""
    info = {}
    order = []
    for para in paragraphs:
        for sent in para.get("sentences", []):
            en = sent.get("en") or ""
            for m in WORD_RE.finditer(en):
                key = norm_key(m.group(0))
                if not key:
                    continue
                if key not in info:
                    info[key] = {
                        "key": key, "word": "I" if key == "i" else key,
                        "count": 1, "ctx": clean_text(en, 220),
                        "target": key in surface_map, "base": surface_map.get(key, ""),
                    }
                    order.append(key)
                else:
                    info[key]["count"] += 1
    return [info[k] for k in order]


def make_glossary_prompt(batch, settings=None):
    lines = []
    for i, it in enumerate(batch, 1):
        tag = " [目标词]" if it.get("target") else ""
        lines.append(f"{i}. {it['word']}{tag} :: {it.get('ctx', '')}")
    n = len(batch)
    settings = settings or {}
    dlabel = DIFFICULTIES[difficulty_of(settings)]["label"]
    return f"""Prepare pre-translated glossary entries for EVERY word in the list below. These words are surface forms as they appear in a short {dlabel} English article. Use the context sentence to pick the meaning actually used in the article.

Word list (surface form, [目标词] marks today's key words, followed by the context sentence):
{chr(10).join(lines)}

Requirements:
- Return EXACTLY {n} entries, in the SAME order as the list. Copy each `word` exactly as given, WITHOUT the [目标词] tag.
- phonetic: IPA in slashes, e.g. "/kɔːrs/" (American English preferred).
- pos: part-of-speech abbreviation(s), e.g. "n.", "v.", "adj.", "adv.", "prep.", "pron.", "conj.", "art."; use short forms only.
- meaning: concise Chinese dictionary definition for this word in this context, at most 24 Chinese characters; no English and no example sentence. If the word is an inflected form of a target word, mention its base form in parentheses, e.g. "批准（approve 的过去式）".
- context: a short Chinese explanation of what the word means in its context sentence, starting with "文中：" and at most 26 Chinese characters.
- forms: ONLY for words marked [目标词], give common inflections/collocations, at most 24 characters, e.g. "复数 courses / 搭配 take a course"; for words NOT marked [目标词], you MUST return "—".
- memory: ONLY for words marked [目标词], give a short Chinese mnemonic (word root, affix, association, or an easily confused word), at most 28 Chinese characters; use "—" if there is no helpful mnemonic. For words NOT marked [目标词], you MUST return "—".
- If a word is a function word (the, to, of, and, etc.), give a simple, accurate Chinese usage note and "—" for forms and memory.
- Keep every field short. Return JSON only with the schema {{"entries":[{{"word":"...","phonetic":"...","pos":"...","meaning":"...","context":"...","forms":"...","memory":"..."}}]}}."""


def _sanitize_glossary_entry(raw: dict, item: dict) -> dict:
    phonetic = clean_text(raw.get("phonetic") or "", 60)
    if phonetic and not phonetic.startswith("/"):
        phonetic = "/" + phonetic.strip("/") + "/"
    pos = clean_text(raw.get("pos") or "", 32)
    meaning = clean_text(raw.get("meaning") or "", 90) or "—"
    context = clean_text(raw.get("context") or "", 110)
    if context and not context.startswith("文中"):
        context = "文中：" + context
    forms = clean_text(raw.get("forms") or "", 80) or "—"
    memory = clean_text(raw.get("memory") or "", 90) or "—"
    if not item.get("target"):
        forms = "—"
        memory = "—"
    out = {
        "word": item["word"], "phonetic": phonetic, "pos": pos, "meaning": meaning,
        "context": context, "forms": forms, "memory": memory, "target": bool(item.get("target")),
    }
    if item.get("base") and item.get("base") != item["key"]:
        out["base"] = item["base"]
    return out


def placeholder_entry(item: dict) -> dict:
    return {
        "word": item["word"], "phonetic": "", "pos": "", "meaning": "暂缺（本地预翻译未完成，可重新生成）",
        "context": "", "forms": "—", "memory": "—", "target": bool(item.get("target")), "failed": True,
    }


def call_glossary(settings: dict, batch, usage_total: dict) -> dict:
    msgs = [{"role": "system", "content": SYSTEM_DICT}, {"role": "user", "content": make_glossary_prompt(batch, settings)}]
    parsed, usage = chat_json(settings, msgs, "glossary", GLOSSARY_SCHEMA, max_tokens=3000, temperature=0.28)
    add_usage(usage_total, usage)
    raw_entries = parsed.get("entries") if isinstance(parsed, dict) else None
    got = {}
    if isinstance(raw_entries, list):
        wanted = {it["key"]: it for it in batch}
        for raw in raw_entries:
            if not isinstance(raw, dict):
                continue
            k = norm_key(clean_text(raw.get("word") or ""))
            k = k.replace("[目标词]", "").strip()
            if k in wanted and k not in got:
                got[k] = _sanitize_glossary_entry(raw, wanted[k])
    return got


def collect_glossary(settings: dict, batch, usage_total: dict, depth: int = 0) -> dict:
    """翻译一批单词；模型漏词时自动重试，仍漏则二分拆小再翻，最后才用占位条目。"""
    got = {}
    if not batch:
        return got
    remaining = list(batch)
    attempts = 2 if len(remaining) > 1 else 3
    for _ in range(attempts):
        try:
            part = call_glossary(settings, remaining, usage_total)
        except GenerationError as e:
            if e.code in FATAL_MODEL_CODES:
                raise
            part = {}
        for k, v in part.items():
            got[k] = v
        remaining = [it for it in remaining if it["key"] not in got]
        if not remaining:
            return got
        time.sleep(0.15)
    if remaining and len(remaining) > 1 and depth < 6:
        mid = len(remaining) // 2
        got.update(collect_glossary(settings, remaining[:mid], usage_total, depth + 1))
        got.update(collect_glossary(settings, remaining[mid:], usage_total, depth + 1))
    elif remaining:
        for it in remaining:
            got[it["key"]] = placeholder_entry(it)
    return got


# ───────────────────────────── 文章存取 ─────────────────────────────

def make_article(article_id, plan, paragraphs, words_meta, lexicon, token_infos, meta, usage_total, duration_ms) -> dict:
    total_en, repairs = 0, 0
    all_tokens = set()
    for para in paragraphs:
        en = " ".join(s["en"] for s in para["sentences"])
        total_en += count_en_words(en)
        all_tokens.update(word_tokens(en))
        repairs += int(para.get("repairs") or 0)
    covered_global = [w["spelling"] for w in words_meta if target_forms(w["spelling"]) & all_tokens]
    missing_global = [w["spelling"] for w in words_meta if w["spelling"] not in covered_global]
    failed = [k for k, v in lexicon.items() if v.get("failed")]
    length_cfg = resolve_length(meta.get("length") or "standard", len(words_meta))
    provider = meta.get("ai_provider") if meta.get("ai_provider") in AI_PROVIDERS else "basalt"
    return {
        "id": article_id,
        "title": plan["title"],
        "title_cn": plan["title_cn"],
        "premise": plan["premise"],
        "created_at": iso_now(),
        "source": meta.get("source") or "demo",
        "ai_provider": provider,
        "source_label": meta.get("source_label") or ("墨墨今日单词" if meta.get("source") == "maimemo" else "演示词库"),
        "word_categories": meta.get("word_categories") or [],
        "topic": meta.get("topic") or "auto",
        "topic_label": TOPIC_LABELS.get(meta.get("topic") or "auto", "不限主题"),
        "length": meta.get("length") or "standard",
        "length_label": length_cfg["label"],
        "length_desc": length_cfg["desc"],
        "difficulty": meta.get("difficulty") if meta.get("difficulty") in DIFFICULTIES else "cet4",
        "difficulty_label": DIFFICULTIES[meta.get("difficulty") if meta.get("difficulty") in DIFFICULTIES else "cet4"]["label"],
        "genre": meta.get("genre") if meta.get("genre") in GENRES else "story",
        "genre_label": GENRES[meta.get("genre") if meta.get("genre") in GENRES else "story"]["label"],
        "paragraphs_count": len(paragraphs),
        "model": meta.get("model") or "",
        "dict_model": meta.get("dict_model") or meta.get("model") or "",
        "model_tier": meta.get("model_tier") or "",
        "model_tier_label": meta.get("model_tier_label") or "",
        "pinned": False,
        "tags": [],
        "words": words_meta,
        "paragraphs": paragraphs,
        "lexicon": lexicon,
        "coverage": {"total": len(words_meta), "covered": len(covered_global), "missing": missing_global},
        "stats": {
            "en_words": total_en,
            "unique_words": len(token_infos),
            "pretranslated": len(token_infos) - len(failed),
            "pretranslate_failed": failed,
            "repairs": repairs,
            "duration_ms": int(duration_ms),
            "usage": usage_total,
            "generator": AI_PROVIDERS[provider]["generator"],
        },
    }


def article_summary(a: dict) -> dict:
    st = a.get("stats") or {}
    dkey = a.get("difficulty") if a.get("difficulty") in DIFFICULTIES else "cet4"
    gkey = a.get("genre") if a.get("genre") in GENRES else "story"
    return {
        "id": a["id"], "title": a.get("title", ""), "title_cn": a.get("title_cn", ""),
        "premise": a.get("premise", ""), "created_at": a.get("created_at", ""),
        "source": a.get("source", "demo"), "source_label": a.get("source_label", ""),
        "ai_provider": a.get("ai_provider") if a.get("ai_provider") in AI_PROVIDERS else "basalt",
        "topic": a.get("topic") if a.get("topic") in TOPICS else "auto",
        "topic_label": a.get("topic_label") or TOPIC_LABELS.get(a.get("topic") or "auto", "不限主题"),
        "length": a.get("length") if a.get("length") in LENGTHS else "standard",
        "length_label": a.get("length_label", ""),
        "length_desc": a.get("length_desc", ""),
        "difficulty": dkey, "difficulty_label": a.get("difficulty_label") or DIFFICULTIES[dkey]["label"],
        "genre": gkey, "genre_label": a.get("genre_label") or GENRES[gkey]["label"],
        "model": a.get("model", ""), "dict_model": a.get("dict_model") or a.get("model", ""),
        "model_tier": a.get("model_tier", ""), "model_tier_label": a.get("model_tier_label", ""),
        "pinned": bool(a.get("pinned")), "tags": normalize_tags(a.get("tags")),
        "archived_at": a.get("archived_at", ""),
        "paragraphs_count": len(a.get("paragraphs") or []),
        "coverage": a.get("coverage") or {"total": 0, "covered": 0, "missing": []},
        "en_words": st.get("en_words", 0), "unique_words": st.get("unique_words", 0),
        "pretranslated": st.get("pretranslated", 0),
    }


def load_articles() -> list[dict]:
    with _lock:
        d = load_json(ARTICLES_FILE, {"articles": []})
        arts = d.get("articles") if isinstance(d, dict) else d
        return [a for a in arts if isinstance(a, dict) and a.get("id")] if isinstance(arts, list) else []


def save_articles(arts: list[dict]):
    with _lock:
        save_json(ARTICLES_FILE, {"articles": arts})


def load_archive() -> list[dict]:
    with _lock:
        d = load_json(ARCHIVE_FILE, {"articles": []})
        arts = d.get("articles") if isinstance(d, dict) else d
        return [a for a in arts if isinstance(a, dict) and a.get("id")] if isinstance(arts, list) else []


def save_archive(arts: list[dict]):
    with _lock:
        save_json(ARCHIVE_FILE, {"articles": arts[:MAX_ARCHIVED_ARTICLES]})


def _archive_articles(items: list[dict]):
    """把文章移入归档（最新归档在前，归档区最多保留 200 篇）。"""
    if not items:
        return
    stamp = iso_now()
    moved = []
    for a in items:
        b = dict(a)
        b["archived_at"] = stamp
        moved.append(b)
    with _lock:
        arch = load_archive()
        ids = {a.get("id") for a in moved}
        arch = moved + [a for a in arch if a.get("id") not in ids]
        save_archive(arch)


def add_article(article: dict):
    """新增文章；书库超过 80 篇时把最旧的自动移入归档，不再直接丢弃。"""
    with _lock:
        arts = load_articles()
        arts = [a for a in arts if a.get("id") != article["id"]]
        arts.insert(0, article)
        overflow = arts[MAX_ACTIVE_ARTICLES:]
        if overflow:
            _archive_articles(overflow)
        save_articles(arts[:MAX_ACTIVE_ARTICLES])


def get_article(article_id: str):
    for a in load_articles():
        if a.get("id") == article_id:
            return a
    return None


def delete_article(article_id: str) -> bool:
    with _lock:
        arts = load_articles()
        new = [a for a in arts if a.get("id") != article_id]
        if len(new) == len(arts):
            return False
        save_articles(new)
        return True


def update_article_meta(article_id: str, body: dict):
    with _lock:
        arts = load_articles()
        for i, a in enumerate(arts):
            if a.get("id") != article_id:
                continue
            if "tags" in body:
                a["tags"] = normalize_tags(body.get("tags"))
            if "pinned" in body:
                a["pinned"] = bool(body.get("pinned"))
            arts[i] = a
            save_articles(arts)
            return a
    raise ApiError("没有找到这篇文章", 404, code="article_not_found")


def archive_article(article_id: str) -> bool:
    with _lock:
        arts = load_articles()
        found = next((a for a in arts if a.get("id") == article_id), None)
        if not found:
            return False
        new = [a for a in arts if a.get("id") != article_id]
        save_articles(new)
        _archive_articles([found])
        return True


def restore_article(article_id: str):
    """从归档恢复到书库；如果书库已满 80 篇，自动把最旧的一篇移入归档。"""
    with _lock:
        arch = load_archive()
        found = next((a for a in arch if a.get("id") == article_id), None)
        if not found:
            return None
        arch = [a for a in arch if a.get("id") != article_id]
        save_archive(arch)
        restored = dict(found)
        restored.pop("archived_at", None)
        arts = load_articles()
        arts = [a for a in arts if a.get("id") != article_id]
        arts.insert(0, restored)
        overflow = arts[MAX_ACTIVE_ARTICLES:]
        if overflow:
            _archive_articles(overflow)
        save_articles(arts[:MAX_ACTIVE_ARTICLES])
        return restored


def delete_archived_article(article_id: str) -> bool:
    with _lock:
        arch = load_archive()
        new = [a for a in arch if a.get("id") != article_id]
        if len(new) == len(arch):
            return False
        save_archive(new)
        return True


# ───────────────────────────── 收藏夹 ─────────────────────────────

def load_favorites() -> list[dict]:
    with _lock:
        d = load_json(FAVORITES_FILE, {"favorites": []})
        favs = d.get("favorites") if isinstance(d, dict) else d
        return [f for f in favs if isinstance(f, dict) and f.get("id")] if isinstance(favs, list) else []


def save_favorites(favs: list[dict]):
    with _lock:
        save_json(FAVORITES_FILE, {"favorites": favs[:800]})


def clean_fav_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ApiError("收藏内容格式不正确", 400, code="bad_favorite")
    typ = str(item.get("type") or "").strip()
    fid = str(item.get("id") or "").strip()[:160]
    if typ not in ("word", "sentence") or not fid:
        raise ApiError("收藏内容缺少类型或 ID", 400, code="bad_favorite")
    base = {
        "id": fid, "type": typ,
        "article_id": clean_text(item.get("article_id") or "", 80),
        "article_title": clean_text(item.get("article_title") or "", 120),
        "created_at": iso_now(),
        "tags": normalize_tags(item.get("tags")),
    }
    if typ == "word":
        base.update({
            "word": clean_text(item.get("word") or "", 64) or "—",
            "phonetic": clean_text(item.get("phonetic") or "", 64),
            "pos": clean_text(item.get("pos") or "", 32),
            "meaning": clean_text(item.get("meaning") or "", 120) or "—",
            "context": clean_text(item.get("context") or "", 140),
            "forms": clean_text(item.get("forms") or "", 100) or "—",
            "memory": clean_text(item.get("memory") or "", 120) or "—",
            "target": bool(item.get("target")),
            "base": clean_text(item.get("base") or "", 64),
            "context_en": clean_text(item.get("context_en") or "", 300),
            "context_cn": clean_text(item.get("context_cn") or "", 300),
        })
    else:
        base.update({
            "en": clean_text(item.get("en") or "", 600),
            "cn": clean_text(item.get("cn") or "", 600),
            "word": clean_text(item.get("word") or "", 64),
        })
        if not base["en"]:
            raise ApiError("收藏的句子不能为空", 400, code="bad_favorite")
    return base


def toggle_favorite(item: dict) -> tuple[list[dict], bool]:
    clean = clean_fav_item(item)
    with _lock:
        favs = load_favorites()
        idx = next((i for i, f in enumerate(favs) if f.get("id") == clean["id"]), None)
        if idx is not None:
            favs.pop(idx)
            save_favorites(favs)
            return favs, False
        favs.insert(0, clean)
        save_favorites(favs)
        return favs, True


def delete_favorite(fid: str) -> list[dict]:
    with _lock:
        favs = load_favorites()
        new = [f for f in favs if f.get("id") != fid]
        if len(new) != len(favs):
            save_favorites(new)
        return new


def update_favorite(fid: str, body: dict) -> tuple[list[dict], dict]:
    with _lock:
        favs = load_favorites()
        for i, f in enumerate(favs):
            if f.get("id") != fid:
                continue
            if "tags" in body:
                f["tags"] = normalize_tags(body.get("tags"))
            f["updated_at"] = iso_now()
            favs[i] = f
            save_favorites(favs)
            return favs, f
    raise ApiError("没有找到这条收藏", 404, code="favorite_not_found")


def bulk_delete_favorites(ids) -> tuple[list[dict], int]:
    if not isinstance(ids, list):
        raise ApiError("缺少要删除的收藏 ID", 400, code="bad_favorite_ids")
    wanted = {str(x).strip() for x in ids if str(x or "").strip()}
    if not wanted:
        raise ApiError("请先选择要删除的收藏", 400, code="bad_favorite_ids")
    with _lock:
        favs = load_favorites()
        new = [f for f in favs if f.get("id") not in wanted]
        removed = len(favs) - len(new)
        if removed:
            save_favorites(new)
        return new, removed


def dedupe_favorites() -> tuple[list[dict], int]:
    """去重：同一单词（不区分大小写）或同一英文整句只保留最新一条，并合并标签。"""
    with _lock:
        favs = load_favorites()
        seen, out = {}, []
        removed = 0
        for f in favs:
            if f.get("type") == "word":
                key = ("word", norm_key(f.get("word") or ""))
            else:
                en = re.sub(r"\s+", " ", str(f.get("en") or "")).strip().lower()
                key = ("sentence", en)
            if key in seen:
                removed += 1
                kept = seen[key]
                merged = normalize_tags(list(kept.get("tags") or []) + list(f.get("tags") or []))
                if merged:
                    kept["tags"] = merged
                continue
            seen[key] = f
            out.append(f)
        if removed:
            save_favorites(out)
        return out, removed


# ───────────────────────────── 记忆卡与间隔复习 ─────────────────────────────

# 记忆阶段 box 0–5；答对升级后的间隔：1 天 / 3 天 / 7 天 / 14 天 / 30 天
REVIEW_KNOWN_DAYS = [0, 1, 3, 7, 14, 30]
REVIEW_FUZZY_DAYS = {0: 0.5, 1: 0.5, 2: 2, 3: 4, 4: 7, 5: 10}


def _day_key(dt: datetime | None = None) -> str:
    return (dt or now_cn()).strftime("%Y-%m-%d")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_progress_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ApiError("记忆卡词条格式不正确", 400, code="bad_progress_item")
    word = clean_text(item.get("word") or "", 64)
    key = norm_key(word)
    if not key or not re.match(r"^[a-z][a-z'\-]{0,40}$", key):
        raise ApiError("记忆卡词条缺少合法的英文单词", 400, code="bad_progress_item")
    meaning = clean_text(item.get("meaning") or "", 120) or "—"
    return {
        "key": key,
        "word": word if word != key else (item.get("word") or key),
        "phonetic": clean_text(item.get("phonetic") or "", 64),
        "pos": clean_text(item.get("pos") or "", 32),
        "meaning": meaning,
        "context": clean_text(item.get("context") or "", 140),
        "forms": clean_text(item.get("forms") or "", 100) or "—",
        "memory": clean_text(item.get("memory") or "", 120) or "—",
        "target": bool(item.get("target")),
        "base": clean_text(item.get("base") or "", 64),
        "context_en": clean_text(item.get("context_en") or "", 320),
        "context_cn": clean_text(item.get("context_cn") or "", 320),
        "article_id": clean_text(item.get("article_id") or "", 80),
        "article_title": clean_text(item.get("article_title") or "", 120),
        "source": clean_text(item.get("source") or "review", 24) or "review",
    }


def _empty_progress() -> dict:
    return {"version": 1, "words": {}, "daily": {}, "streak": {"count": 0, "last": ""}, "updated_at": iso_now()}


def load_progress() -> dict:
    with _lock:
        d = load_json(PROGRESS_FILE, _empty_progress())
        if not isinstance(d, dict):
            d = _empty_progress()
        words = d.get("words") if isinstance(d.get("words"), dict) else {}
        daily = d.get("daily") if isinstance(d.get("daily"), dict) else {}
        streak = d.get("streak") if isinstance(d.get("streak"), dict) else {"count": 0, "last": ""}
        return {"version": 1, "words": words, "daily": daily, "streak": streak, "updated_at": d.get("updated_at") or iso_now()}


def save_progress(prog: dict):
    with _lock:
        prog["updated_at"] = iso_now()
        # 只保留最近 120 天的每日统计
        cutoff = (now_cn() - timedelta(days=120)).strftime("%Y-%m-%d")
        prog["daily"] = {k: v for k, v in (prog.get("daily") or {}).items() if k >= cutoff}
        save_json(PROGRESS_FILE, prog)


def _mastery_of(st: dict) -> str:
    box = int(st.get("box") or 0)
    if box >= 4:
        return "mastered"
    if box >= 1:
        return "learning"
    return "relearning" if int(st.get("reviews") or 0) > 0 else "new"


def progress_stats(prog: dict) -> dict:
    words = prog.get("words") or {}
    now_ms = _now_ms()
    today = _day_key()
    due = 0
    mastered = 0
    learning = 0
    relearning = 0
    for st in words.values():
        if not isinstance(st, dict):
            continue
        m = _mastery_of(st)
        if m == "mastered":
            mastered += 1
        elif m == "learning":
            learning += 1
        elif m == "relearning":
            relearning += 1
        if int(st.get("due") or 0) <= now_ms:
            due += 1
    daily = prog.get("daily") or {}
    today_d = daily.get(today) if isinstance(daily.get(today), dict) else {}
    # 最近 7 天柱状数据（从 6 天前到今天）
    week = []
    for i in range(6, -1, -1):
        day = (now_cn() - timedelta(days=i))
        k = day.strftime("%Y-%m-%d")
        d = daily.get(k) if isinstance(daily.get(k), dict) else {}
        week.append({"date": k, "label": "日一二三四五六"[((day.weekday() + 1) % 7)], "today": i == 0, "reviews": int(d.get("reviews") or 0)})
    return {
        "total": len(words), "due": due, "mastered": mastered, "learning": learning, "relearning": relearning,
        "today": {"reviews": int(today_d.get("reviews") or 0), "known": int(today_d.get("known") or 0), "fuzzy": int(today_d.get("fuzzy") or 0), "forgot": int(today_d.get("forgot") or 0)},
        "streak": int((prog.get("streak") or {}).get("count") or 0),
        "streak_last": str((prog.get("streak") or {}).get("last") or ""),
        "week": week,
        "server_now": now_ms,
    }


def _date_key_from_iso(v) -> str:
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CN_TZ)
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d")
    except Exception:
        return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else ""


def _heat_level(count: int) -> int:
    if count <= 0:
        return 0
    if count <= 2:
        return 1
    if count <= 6:
        return 2
    if count <= 12:
        return 3
    return 4


def learning_stats() -> dict:
    """汇总学习统计：活跃热力图、今日目标、记忆掌握分布、近 30 天记得率、内容分布。"""
    prog = load_progress()
    active_arts = load_articles()
    archived_arts = load_archive()
    all_arts = active_arts + archived_arts
    favs = load_favorites()
    now = now_cn()
    today = now.date()
    today_key = today.strftime("%Y-%m-%d")

    days = {}

    def ensure(dk: str) -> dict:
        if dk not in days:
            days[dk] = {"reviews": 0, "known": 0, "fuzzy": 0, "forgot": 0, "articles": 0, "favorites": 0}
        return days[dk]

    for dk, d in (prog.get("daily") or {}).items():
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(dk)) or not isinstance(d, dict):
            continue
        row = ensure(str(dk))
        row["reviews"] += int(d.get("reviews") or 0)
        row["known"] += int(d.get("known") or 0)
        row["fuzzy"] += int(d.get("fuzzy") or 0)
        row["forgot"] += int(d.get("forgot") or 0)
    for a in all_arts:
        dk = _date_key_from_iso(a.get("created_at"))
        if dk:
            ensure(dk)["articles"] += 1
    for f in favs:
        dk = _date_key_from_iso(f.get("created_at"))
        if dk:
            ensure(dk)["favorites"] += 1
    for row in days.values():
        row["count"] = row["reviews"] + row["articles"] + row["favorites"]
        row["level"] = _heat_level(row["count"])

    active_keys = sorted(k for k, d in days.items() if d["count"] > 0 and k <= today_key)
    active_set = set(active_keys)
    best_streak, run, prev_date = 0, 0, None
    for k in active_keys:
        try:
            dt = datetime.strptime(k, "%Y-%m-%d").date()
        except ValueError:
            continue
        run = run + 1 if prev_date is not None and (dt - prev_date).days == 1 else 1
        best_streak = max(best_streak, run)
        prev_date = dt
    study_streak = 0
    cursor = today if today_key in active_set else (today - timedelta(days=1))
    while cursor.strftime("%Y-%m-%d") in active_set:
        study_streak += 1
        cursor -= timedelta(days=1)

    cutoff30 = (today - timedelta(days=29)).strftime("%Y-%m-%d")
    active_days_30 = sum(1 for k in active_keys if cutoff30 <= k <= today_key)

    # 近 7 天
    week = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        dk = d.strftime("%Y-%m-%d")
        row = days.get(dk) or {"reviews": 0, "articles": 0, "favorites": 0, "count": 0, "level": 0}
        week.append({
            "date": dk, "md": dk[5:], "label": "日一二三四五六"[(d.weekday() + 1) % 7], "today": i == 0,
            "reviews": row["reviews"], "articles": row["articles"], "favorites": row["favorites"], "count": row["count"],
        })
    week_totals = {
        "reviews": sum(x["reviews"] for x in week),
        "articles": sum(x["articles"] for x in week),
        "favorites": sum(x["favorites"] for x in week),
    }

    # 13 周热力图（周一到周日，共 91 天，最后一行是本周）
    monday = today - timedelta(days=today.weekday())
    start = monday - timedelta(weeks=12)
    heatmap = []
    for i in range(91):
        d = start + timedelta(days=i)
        dk = d.strftime("%Y-%m-%d")
        row = days.get(dk) or {"reviews": 0, "articles": 0, "favorites": 0, "count": 0, "level": 0}
        heatmap.append({
            "date": dk, "md": dk[5:], "weekday": d.weekday(), "reviews": row["reviews"],
            "articles": row["articles"], "favorites": row["favorites"], "count": row["count"],
            "level": row["level"], "future": d > today, "today": d == today,
        })

    # 近 30 天记得率
    acc_known = acc_fuzzy = acc_forgot = 0
    for dk, row in days.items():
        if cutoff30 <= dk <= today_key:
            acc_known += row["known"]
            acc_fuzzy += row["fuzzy"]
            acc_forgot += row["forgot"]
    acc_total = acc_known + acc_fuzzy + acc_forgot
    known_rate = int(round(acc_known * 100 / acc_total)) if acc_total else None

    # 记忆卡掌握分布
    words = prog.get("words") or {}
    mastery = {"new": 0, "learning": 0, "relearning": 0, "mastered": 0, "total": 0, "due": 0}
    now_ms = _now_ms()
    for st in words.values():
        if not isinstance(st, dict):
            continue
        m = _mastery_of(st)
        mastery[m] = mastery.get(m, 0) + 1
        mastery["total"] += 1
        if int(st.get("due") or 0) <= now_ms:
            mastery["due"] += 1

    # 内容分布（书库 + 归档）
    genre_counts = {k: 0 for k in GENRE_KEYS}
    diff_counts = {k: 0 for k in DIFFICULTY_KEYS}
    topic_counts = {k: 0 for k in TOPIC_LABELS}
    for a in all_arts:
        g = a.get("genre") if a.get("genre") in GENRES else "story"
        d = a.get("difficulty") if a.get("difficulty") in DIFFICULTIES else "cet4"
        t = a.get("topic") if a.get("topic") in TOPICS else "auto"
        genre_counts[g] += 1
        diff_counts[d] += 1
        topic_counts[t] = topic_counts.get(t, 0) + 1

    def _dist(counts, labels):
        rows = [{"id": k, "label": labels[k], "count": counts.get(k, 0)} for k in labels]
        return sorted([r for r in rows if r["count"] > 0], key=lambda r: (-r["count"], r["label"]))

    today_row = days.get(today_key) or {"reviews": 0, "known": 0, "fuzzy": 0, "forgot": 0, "articles": 0, "favorites": 0}
    word_favs = sum(1 for f in favs if f.get("type") == "word")
    sent_favs = sum(1 for f in favs if f.get("type") == "sentence")
    total_en = sum(int((a.get("stats") or {}).get("en_words") or 0) for a in all_arts)
    total_unique = sum(int((a.get("stats") or {}).get("unique_words") or 0) for a in all_arts)

    goals = [
        {"id": "reviews", "label": "复习记忆卡", "value": int(today_row["reviews"]), "target": 20, "unit": "次"},
        {"id": "articles", "label": "生成一篇新短文", "value": int(today_row["articles"]), "target": 1, "unit": "篇"},
        {"id": "favorites", "label": "收藏单词或整句", "value": int(today_row["favorites"]), "target": 2, "unit": "条"},
    ]

    return {
        "today": today_key,
        "today_data": {
            "reviews": int(today_row["reviews"]), "known": int(today_row["known"]),
            "fuzzy": int(today_row["fuzzy"]), "forgot": int(today_row["forgot"]),
            "articles": int(today_row["articles"]), "favorites": int(today_row["favorites"]),
        },
        "goals": goals,
        "overview": {
            "articles_total": len(all_arts), "articles_active": len(active_arts), "articles_archived": len(archived_arts),
            "en_words": total_en, "unique_words": total_unique,
            "favorites_total": len(favs), "favorites_words": word_favs, "favorites_sentences": sent_favs,
            "study_streak": study_streak, "best_streak": best_streak, "active_days_30": active_days_30,
            "known_rate": known_rate, "accuracy_total": acc_total,
            "active_max": MAX_ACTIVE_ARTICLES, "archive_max": MAX_ARCHIVED_ARTICLES,
        },
        "week": week,
        "week_totals": week_totals,
        "heatmap": heatmap,
        "accuracy": {"days": 30, "total": acc_total, "known": acc_known, "fuzzy": acc_fuzzy, "forgot": acc_forgot, "known_rate": known_rate},
        "mastery": mastery,
        "content": {
            "genres": _dist(genre_counts, {k: v["label"] for k, v in GENRES.items()}),
            "difficulties": _dist(diff_counts, {k: v["label"] for k, v in DIFFICULTIES.items()}),
            "topics": _dist(topic_counts, TOPIC_LABELS),
            "total": len(all_arts),
        },
    }


def _touch_streak(prog: dict):
    streak = prog.setdefault("streak", {"count": 0, "last": ""})
    today = _day_key()
    last = str(streak.get("last") or "")
    if last == today:
        return
    y = (now_cn() - timedelta(days=1)).strftime("%Y-%m-%d")
    streak["count"] = int(streak.get("count") or 0) + 1 if last == y else 1
    streak["last"] = today


def _apply_rating(prog: dict, item: dict, rating: str, count_daily: bool = True) -> dict:
    clean = _clean_progress_item(item)
    key = clean["key"]
    now_ms = _now_ms()
    words = prog.setdefault("words", {})
    old = words.get(key) if isinstance(words.get(key), dict) else {}
    st = dict(old) if old else {}
    # 只在旧值缺失时用新快照补全，避免旧词丢字段
    for k, v in clean.items():
        if k == "source":
            continue
        if v not in ("", "—", None) or k not in st:
            st[k] = v
    if "word" not in st or not st.get("word"):
        st["word"] = clean["word"]
    old_box = max(0, min(5, int(st.get("box") or 0)))
    if rating == "known":
        new_box = min(5, old_box + 1)
        days = REVIEW_KNOWN_DAYS[new_box]
        due = now_ms + int(days * 86400 * 1000)
        st["known_count"] = int(st.get("known_count") or 0) + 1
    elif rating == "fuzzy":
        new_box = max(1, old_box)
        days = REVIEW_FUZZY_DAYS.get(new_box, 1)
        due = now_ms + int(days * 86400 * 1000)
        st["fuzzy_count"] = int(st.get("fuzzy_count") or 0) + 1
    else:  # forgot
        new_box = 0
        due = now_ms + 5 * 60 * 1000
        st["lapses"] = int(st.get("lapses") or 0) + 1
        st["forgot_count"] = int(st.get("forgot_count") or 0) + 1
    st["box"] = new_box
    st["due"] = due
    st["last_review"] = now_ms
    st["reviews"] = int(st.get("reviews") or 0) + 1
    st["mastery"] = _mastery_of(st)
    st["created_at"] = st.get("created_at") or iso_now()
    st["updated_at"] = iso_now()
    st["source"] = clean.get("source") if not old else st.get("source", "review")
    words[key] = st
    if count_daily:
        daily = prog.setdefault("daily", {})
        today = _day_key()
        d = daily.get(today) if isinstance(daily.get(today), dict) else {}
        d["reviews"] = int(d.get("reviews") or 0) + 1
        d[rating] = int(d.get(rating) or 0) + 1
        daily[today] = d
        _touch_streak(prog)
    return st


def rate_progress(body: dict) -> dict:
    rating = str(body.get("rating") or "").strip().lower()
    if rating not in ("known", "fuzzy", "forgot"):
        raise ApiError("复习评价只能是 known / fuzzy / forgot", 400, code="bad_rating")
    item = body.get("item")
    if not isinstance(item, dict):
        raise ApiError("缺少词条信息", 400, code="bad_progress_item")
    with _lock:
        prog = load_progress()
        st = _apply_rating(prog, item, rating)
        save_progress(prog)
        return {"ok": True, "word_state": st, "stats": progress_stats(prog), "words": prog["words"]}


def import_progress_words(body: dict) -> dict:
    items = body.get("items")
    if not isinstance(items, list):
        raise ApiError("缺少要加入复习的单词列表", 400, code="bad_progress_item")
    reason = clean_text(body.get("source") or "quiz", 24) or "quiz"
    changed = 0
    with _lock:
        prog = load_progress()
        now_ms = _now_ms()
        words = prog.setdefault("words", {})
        for item in items[:80]:
            if not isinstance(item, dict):
                continue
            try:
                clean = _clean_progress_item(item)
            except ApiError:
                continue
            key = clean["key"]
            old = words.get(key) if isinstance(words.get(key), dict) else None
            if old is None:
                clean["source"] = reason
                st = dict(clean)
                st.update({
                    "box": 0, "due": now_ms, "last_review": 0, "reviews": 0,
                    "lapses": 0, "known_count": 0, "fuzzy_count": 0, "forgot_count": 0,
                    "quiz_wrong": 1, "mastery": "new",
                    "created_at": iso_now(), "updated_at": iso_now(),
                })
                words[key] = st
                changed += 1
            else:
                # 错词优先进入下一轮复习；不覆盖已有的掌握记录以外的基础信息
                for k, v in clean.items():
                    if k == "source":
                        continue
                    if v not in ("", "—", None) and not old.get(k):
                        old[k] = v
                old["due"] = min(int(old.get("due") or now_ms), now_ms)
                old["box"] = min(int(old.get("box") or 0), 1)
                old["quiz_wrong"] = int(old.get("quiz_wrong") or 0) + 1
                old["last_wrong_at"] = now_ms
                old["updated_at"] = iso_now()
                old["mastery"] = _mastery_of(old)
                changed += 1
        if changed:
            save_progress(prog)
        return {"ok": True, "changed": changed, "stats": progress_stats(prog), "words": prog["words"]}


# ───────────────────────────── SSE 生成 ─────────────────────────────

def stream_generate(handler, body: dict):
    raw_words = body.get("words")
    if not isinstance(raw_words, list) or not raw_words:
        raise ApiError("缺少单词列表，无法生成文章。", 400, code="no_words")
    words_meta, seen = [], set()
    for it in raw_words:
        if isinstance(it, str):
            it = {"spelling": it}
        if not isinstance(it, dict):
            continue
        sp = re.sub(r"\s+", " ", str(it.get("spelling") or "").replace("’", "'").strip())
        if not sp or not SINGLE_WORD_RE.match(sp):
            continue
        low = norm_key(sp)
        if low in seen:
            continue
        seen.add(low)
        cat = str(it.get("category") or "").strip().lower()
        if cat not in WORD_CATEGORIES:
            cat = ""
        words_meta.append({
            "spelling": sp if sp == "I" else low,
            "voc_id": str(it.get("voc_id") or ""),
            "is_new": bool(it.get("is_new")),
            "is_finished": bool(it.get("is_finished")),
            "category": cat,
        })
        if len(words_meta) >= WORD_COUNT_MAX:
            break
    if not words_meta:
        raise ApiError("没有有效的英文单词可用于生成。", 400, code="no_valid_words")

    settings = get_settings()
    topic = body.get("topic") if body.get("topic") in TOPICS else settings["topic"]
    if topic not in TOPICS:
        topic = "auto"
    length_key = body.get("length") if body.get("length") in LENGTHS else settings["length"]
    if length_key not in LENGTHS:
        length_key = "standard"
    difficulty = body.get("difficulty") if body.get("difficulty") in DIFFICULTIES else settings.get("difficulty")
    if difficulty not in DIFFICULTIES:
        difficulty = "cet4"
    genre = body.get("genre") if body.get("genre") in GENRES else settings.get("genre")
    if genre not in GENRES:
        genre = "story"
    if genre == "exam" and topic == "story":
        # 真题阅读风不接受虚构「人物故事」主题，后端兜底切回 exam 自动选题
        topic = "auto"
    tier_key = body.get("model_tier") if body.get("model_tier") in MODEL_TIERS else settings.get("model_tier")
    if tier_key not in MODEL_TIERS:
        tier_key = "balanced"
    models = resolve_models(settings, tier_key)
    ai_provider = ai_provider_key(settings)
    ai_provider_label = AI_PROVIDERS[ai_provider]["label"]
    write_settings = settings_with_model(settings, models["write_model"])
    write_settings.update({"_difficulty": difficulty, "_genre": genre})
    dict_settings = settings_with_model(settings, models["dict_model"])
    dict_settings.update({"_difficulty": difficulty, "_genre": genre})
    length_cfg = resolve_length(length_key, len(words_meta))
    p = length_cfg["paragraphs"]
    if p > len(words_meta):
        if len(words_meta) >= 4:
            p = max(2, min(p, len(words_meta)))
        else:
            p = max(1, len(words_meta))
        length_cfg["paragraphs"] = p
    source = body.get("source") if body.get("source") in ("maimemo", "demo") else "demo"
    selected_cats = normalize_word_categories(body.get("word_categories")) if source == "maimemo" else []
    if source == "maimemo":
        source_label = "墨墨今日单词" + (" · " + word_categories_label(selected_cats) if selected_cats else "")
    else:
        source_label = body.get("source_label") or "演示词库"
    model = models["write_model"]
    dict_model = models["dict_model"]

    # 切到 SSE
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True

    def emit(obj: dict):
        try:
            chunk = ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
            handler.wfile.write(chunk)
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            raise ClientGone()

    started = time.time()
    article_id = "art_" + str(int(started)) + "_" + secrets.token_hex(2)
    words_spelling = [w["spelling"] for w in words_meta]
    surface_map, _ = build_target_form_map(words_spelling)
    chunks = split_words(words_spelling, p) if p > 0 else []
    usage_total = new_usage()

    def elapsed_ms() -> int:
        return int((time.time() - started) * 1000)

    try:
        emit({"type": "meta", "article_id": article_id, "model": model, "dict_model": dict_model,
              "ai_provider": ai_provider, "provider_label": ai_provider_label,
              "model_tier": tier_key, "model_tier_label": models["tier_label"],
              "difficulty": difficulty, "difficulty_label": DIFFICULTIES[difficulty]["label"],
              "genre": genre, "genre_label": GENRES[genre]["label"],
              "paragraphs": p,
              "word_count": len(words_meta), "source": source, "source_label": source_label,
              "topic": topic, "length": length_key, "length_desc": length_cfg.get("desc", ""), "started_at": iso_now()})

        emit({"type": "stage", "stage": "plan", "status": "start", "label": "构思文章大纲",
              "detail": f"正在为 {len(words_meta)} 个单词安排内容（{DIFFICULTIES[difficulty]['label']} · {GENRES[genre]['label']}）…"})
        plan = generate_plan(write_settings, chunks, topic, p, length_cfg)
        add_usage(usage_total, plan.get("usage") or {})
        emit({"type": "plan", "title": plan["title"], "title_cn": plan["title_cn"],
              "premise": plan["premise"], "beats": plan["beats"]})
        emit({"type": "stage", "stage": "plan", "status": "done", "label": "文章大纲已就绪",
              "detail": plan["title"]})

        paragraphs = []
        covered_so_far = 0
        for k in range(p):
            chunk_words = chunks[k] if k < len(chunks) else []
            emit({"type": "stage", "stage": f"p{k + 1}", "status": "start", "index": k + 1, "total": p,
                  "label": f"第 {k + 1} 段", "detail": " / ".join(chunk_words)})
            sents, usage = generate_paragraph(write_settings, plan, p, k, chunk_words, length_cfg, paragraphs)
            add_usage(usage_total, usage)
            sents, rounds, rep_usages, _ = repair_paragraph(
                write_settings, plan, k, chunk_words, sents, length_cfg, paragraphs, max_rounds=2
            )
            for u in rep_usages:
                add_usage(usage_total, u)
            sents, tight_n, tight_usages = tighten_paragraph(
                write_settings, plan, k, chunk_words, sents, length_cfg, max_attempts=2
            )
            for u in tight_usages:
                add_usage(usage_total, u)
            rounds += tight_n
            hits, miss = covered_words(chunk_words, " ".join(s["en"] for s in sents))
            para = {
                "index": k + 1, "beat": plan["beats"][k], "sentences": sents,
                "translation": "".join(s.get("cn", "") for s in sents),
                "assigned_words": chunk_words, "covered": hits, "missing": miss, "repairs": rounds,
            }
            paragraphs.append(para)
            covered_so_far += len(hits)
            emit({"type": "paragraph", "index": k + 1, "total": p, "paragraph": para,
                  "covered_total": covered_so_far, "word_count": len(words_meta)})
            emit({"type": "stage", "stage": f"p{k + 1}", "status": "done", "index": k + 1, "total": p,
                  "missing": miss, "repairs": rounds, "label": f"第 {k + 1} 段",
                  "detail": "无漏词" if not miss else f"待补 {len(miss)} 词"})

        emit({"type": "stage", "stage": "verify", "status": "start", "label": "校验单词覆盖",
              "detail": f"检查 {len(words_meta)} 个目标词是否全部出现在正文中"})
        all_tokens = set()
        for para in paragraphs:
            for sent in para.get("sentences", []):
                all_tokens.update(word_tokens(sent.get("en") or ""))
        all_covered = [w for w in words_spelling if target_forms(w) & all_tokens]
        all_missing = [w for w in words_spelling if w not in all_covered]
        emit({"type": "verify", "total": len(words_meta), "covered": len(all_covered), "missing": all_missing})
        emit({"type": "stage", "stage": "verify", "status": "done", "label": "单词覆盖校验完成",
              "detail": f"{len(all_covered)} / {len(words_meta)} 词已融入正文" + ("" if not all_missing else f"（缺：{', '.join(all_missing)}）")})

        token_infos = collect_tokens(paragraphs, surface_map)
        # 目标词若在正文中只以屈折形式出现（如 approve → approved），补一份原形词条；
        # 这样点词表、做小测、翻记忆卡时，显示的单词、音标与释义都对应原形，不会串成过去式。
        present_keys = {t["key"] for t in token_infos}
        base_extra = []
        for w in words_meta:
            k = norm_key(w["spelling"])
            if not k or k in present_keys:
                continue
            forms = target_forms(w["spelling"])
            ctx = ""
            for para in paragraphs:
                for sent in para.get("sentences", []):
                    en_s = sent.get("en") or ""
                    if forms & set(word_tokens(en_s)):
                        ctx = clean_text(en_s, 220)
                        break
                if ctx:
                    break
            if not ctx:
                ctx = clean_text(plan.get("premise") or "", 220)
            base_extra.append({"key": k, "word": w["spelling"], "count": 0, "ctx": ctx, "target": True, "base": ""})
            present_keys.add(k)
        token_infos = token_infos + base_extra
        emit({"type": "stage", "stage": "glossary", "status": "start", "label": "预翻译全文词条",
              "detail": f"共 {len(token_infos)} 个不同单词，全部由{ai_provider_label}提前译好" + (f"（含 {len(base_extra)} 个目标词原形）" if base_extra else "")})
        lexicon = {}
        extra_keys = {x["key"] for x in base_extra}
        emit({"type": "glossary", "done": 0, "total": len(token_infos)})
        batch_size = 25
        for i in range(0, len(token_infos), batch_size):
            batch = token_infos[i:i + batch_size]
            got = collect_glossary(dict_settings, batch, usage_total)
            for ek in extra_keys:
                if ek in got and isinstance(got[ek], dict):
                    got[ek]["target"] = True
            lexicon.update(got)
            emit({"type": "glossary", "done": min(len(lexicon), len(token_infos)), "total": len(token_infos)})
        failed = [k for k, v in lexicon.items() if v.get("failed")]
        emit({"type": "stage", "stage": "glossary", "status": "done", "label": "全文词条预翻译完成",
              "detail": f"已预翻译 {len(token_infos) - len(failed)} / {len(token_infos)} 个词条，点击即查，无需等待"})

        emit({"type": "stage", "stage": "save", "status": "start", "label": "整理并保存文章", "detail": "写入本地书库…"})
        duration_ms = elapsed_ms()
        article = make_article(article_id, plan, paragraphs, words_meta, lexicon, token_infos, {
            "source": source, "source_label": source_label, "word_categories": selected_cats,
            "topic": topic, "length": length_key,
            "difficulty": difficulty, "genre": genre,
            "model": model, "dict_model": dict_model,
            "ai_provider": ai_provider,
            "model_tier": tier_key, "model_tier_label": models["tier_label"],
        }, usage_total, duration_ms)
        add_article(article)
        emit({"type": "stage", "stage": "save", "status": "done", "label": "已保存到往期书库", "detail": article["title"]})
        emit({"type": "done", "id": article_id, "coverage": article["coverage"],
              "pretranslated": article["stats"]["pretranslated"], "unique_words": len(token_infos),
              "en_words": article["stats"]["en_words"], "duration_ms": duration_ms,
              "failed": failed})
    except ClientGone:
        return
    except ApiError as e:
        try:
            emit({"type": "error", "message": e.message, "hint": e.hint, "code": e.code})
        except ClientGone:
            pass
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        try:
            emit({"type": "error", "message": f"生成失败：{e}", "hint": "请稍后重试，或查看服务窗口中的错误信息。", "code": "internal"})
        except ClientGone:
            pass


# ───────────────────────────── HTTP 服务 ─────────────────────────────

class WordleafHandler(BaseHTTPRequestHandler):
    server_version = "Wordleaf/" + APP_VERSION

    def log_message(self, fmt, *args):
        try:
            sys.stdout.write("[%s] %s\n" % (now_cn().strftime("%H:%M:%S"), fmt % args))
            sys.stdout.flush()
        except Exception:
            pass

    def _send_bytes(self, status: int, data: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def send_json(self, status: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8")

    def send_error_json(self, err: ApiError):
        payload = {"ok": False, "error": err.message, "hint": err.hint, "code": err.code}
        payload.update(err.extra or {})
        self.send_json(err.status, payload)

    def read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 2_000_000:
            raise ApiError("请求内容过大。", 413)
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError("请求内容不是合法的 JSON。", 400)
        if not isinstance(obj, dict):
            raise ApiError("请求内容格式不正确。", 400)
        return obj

    def route_path(self) -> str:
        return urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"

    def route_query(self) -> dict:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return {k: v[-1] for k, v in q.items() if v}

    def route(self, method: str):
        path = self.route_path()
        try:
            if method == "GET":
                if path in ("/", "/index.html"):
                    self.serve_index()
                elif path == "/favicon.ico":
                    self.send_response(204)
                    self.end_headers()
                elif path == "/api/status":
                    self.api_status()
                elif path == "/api/settings":
                    s = get_settings()
                    self.send_json(200, {"ok": True, "settings": public_settings(s)})
                elif path == "/api/articles":
                    arts = load_articles()
                    arch = load_archive()
                    self.send_json(200, {
                        "ok": True, "articles": [article_summary(a) for a in arts],
                        "archive_count": len(arch),
                        "limits": {"active_max": MAX_ACTIVE_ARTICLES, "archive_max": MAX_ARCHIVED_ARTICLES},
                    })
                elif path == "/api/archive":
                    arch = load_archive()
                    self.send_json(200, {
                        "ok": True, "articles": [article_summary(a) for a in arch],
                        "archive_count": len(arch),
                    })
                elif path == "/api/stats":
                    self.send_json(200, {"ok": True, "stats": learning_stats()})
                elif path.startswith("/api/articles/"):
                    aid = urllib.parse.unquote(path[len("/api/articles/"):])
                    if "/" in aid:
                        raise ApiError("接口不存在", 404, code="not_found")
                    art = get_article(aid)
                    if not art:
                        raise ApiError("文章不存在或已被删除。", 404, code="not_found")
                    self.send_json(200, {"ok": True, "article": art})
                elif path == "/api/favorites":
                    self.send_json(200, {"ok": True, "favorites": load_favorites()})
                elif path == "/api/progress":
                    prog = load_progress()
                    self.send_json(200, {"ok": True, "words": prog.get("words") or {}, "stats": progress_stats(prog)})
                elif path == "/api/health":
                    self.send_json(200, {"ok": True, "service": "wordleaf", "version": APP_VERSION, "time": iso_now()})
                else:
                    raise ApiError("接口不存在", 404, code="not_found")
            elif method == "POST":
                if path == "/api/settings":
                    s = update_settings(self.read_json())
                    self.send_json(200, {"ok": True, "settings": public_settings(s)})
                elif path == "/api/momo/test":
                    body = self.read_json()
                    token = str(body.get("token") or "").strip() or get_settings().get("momo_token", "").strip()
                    data = momo_probe(token)
                    items = data["items"]
                    new_n = sum(1 for x in items if x.get("is_new"))
                    counts = data.get("category_counts") or count_word_categories(items)
                    self.send_json(200, {
                        "ok": True, "count": len(items), "new_count": new_n,
                        "progress": data.get("progress"), "preview": [x["spelling"] for x in items[:10]],
                        "skipped": data.get("skipped", 0),
                        "categories": word_category_payload(counts),
                        "message": "连接成功" if items else "连接成功，但今天还没有学习单词（请先在墨墨 App 打开今日学习并开启自动同步）",
                    })
                elif path in ("/api/basalt/test", "/api/ai/test"):
                    body = self.read_json()
                    s = get_settings()
                    if body.get("ai_provider") in AI_PROVIDERS:
                        s["ai_provider"] = body["ai_provider"]
                    if ai_provider_key(s) == "deepseek":
                        if body.get("deepseek_base"):
                            s["deepseek_base"] = normalize_base_url(body["deepseek_base"], default=DEFAULT_SETTINGS["deepseek_base"],
                                                                     label="DeepSeek API", code="bad_deepseek_url")
                        if "deepseek_model" in body and body["deepseek_model"]:
                            s["deepseek_model"] = str(body["deepseek_model"]).strip()
                        if body.get("deepseek_key") is not None and str(body["deepseek_key"]).strip():
                            s["deepseek_key"] = str(body["deepseek_key"]).strip()
                    else:
                        if body.get("basalt_base"):
                            s["basalt_base"] = normalize_base_url(body["basalt_base"], default=DEFAULT_SETTINGS["basalt_base"],
                                                                   label="Basalt", code="bad_basalt_url")
                        if "basalt_model" in body and body["basalt_model"]:
                            s["basalt_model"] = str(body["basalt_model"]).strip()
                        if body.get("basalt_key") is not None and str(body["basalt_key"]).strip():
                            s["basalt_key"] = str(body["basalt_key"]).strip()
                    st = basalt_status(s, use_cache=False)
                    self.send_json(200, {"ok": True, **st})
                elif path == "/api/words/sample":
                    body = self.read_json()
                    res = sample_words(body.get("count", WORD_COUNT_DEFAULT), bool(body.get("force_demo")), body.get("categories"))
                    self.send_json(200, {"ok": True, **res})
                elif path == "/api/generate":
                    body = self.read_json()
                    stream_generate(self, body)
                elif path == "/api/favorites":
                    body = self.read_json()
                    favs, active = toggle_favorite(body.get("item"))
                    self.send_json(200, {"ok": True, "favorites": favs, "active": active})
                elif path == "/api/favorites/update":
                    body = self.read_json()
                    favs, item = update_favorite(str(body.get("id") or "").strip(), body)
                    self.send_json(200, {"ok": True, "favorites": favs, "item": item})
                elif path == "/api/favorites/delete":
                    body = self.read_json()
                    favs, removed = bulk_delete_favorites(body.get("ids"))
                    self.send_json(200, {"ok": True, "favorites": favs, "removed": removed})
                elif path == "/api/favorites/dedupe":
                    favs, removed = dedupe_favorites()
                    self.send_json(200, {"ok": True, "favorites": favs, "removed": removed})
                elif path.startswith("/api/articles/") and path.endswith("/meta"):
                    aid = urllib.parse.unquote(path[len("/api/articles/"):-len("/meta")])
                    if not aid or "/" in aid:
                        raise ApiError("接口不存在", 404, code="not_found")
                    art = update_article_meta(aid, self.read_json())
                    self.send_json(200, {"ok": True, "article": article_summary(art)})
                elif path.startswith("/api/articles/") and path.endswith("/archive"):
                    aid = urllib.parse.unquote(path[len("/api/articles/"):-len("/archive")])
                    if not aid or "/" in aid:
                        raise ApiError("接口不存在", 404, code="not_found")
                    if not archive_article(aid):
                        raise ApiError("文章不存在或已被删除。", 404, code="not_found")
                    self.send_json(200, {"ok": True, "archive_count": len(load_archive())})
                elif path.startswith("/api/archive/") and path.endswith("/restore"):
                    aid = urllib.parse.unquote(path[len("/api/archive/"):-len("/restore")])
                    if not aid or "/" in aid:
                        raise ApiError("接口不存在", 404, code="not_found")
                    art = restore_article(aid)
                    if not art:
                        raise ApiError("归档中没有这篇文章。", 404, code="not_found")
                    self.send_json(200, {"ok": True, "article": article_summary(art)})
                elif path == "/api/progress/rate":
                    self.send_json(200, rate_progress(self.read_json()))
                elif path == "/api/progress/import":
                    self.send_json(200, import_progress_words(self.read_json()))
                else:
                    raise ApiError("接口不存在", 404, code="not_found")
            elif method == "DELETE":
                if path.startswith("/api/articles/"):
                    aid = urllib.parse.unquote(path[len("/api/articles/"):])
                    if not delete_article(aid):
                        raise ApiError("文章不存在或已被删除。", 404, code="not_found")
                    self.send_json(200, {"ok": True})
                elif path.startswith("/api/archive/"):
                    aid = urllib.parse.unquote(path[len("/api/archive/"):])
                    if not aid or "/" in aid or not delete_archived_article(aid):
                        raise ApiError("归档中没有这篇文章。", 404, code="not_found")
                    self.send_json(200, {"ok": True, "archive_count": len(load_archive())})
                elif path.startswith("/api/favorites/"):
                    fid = urllib.parse.unquote(path[len("/api/favorites/"):])
                    self.send_json(200, {"ok": True, "favorites": delete_favorite(fid)})
                else:
                    raise ApiError("接口不存在", 404, code="not_found")
            else:
                raise ApiError("不支持的请求方法", 405)
        except ApiError as e:
            self.send_error_json(e)
        except ClientGone:
            return
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            try:
                self.send_json(500, {"ok": False, "error": f"服务内部错误：{e}", "hint": "请查看服务窗口日志后重试。", "code": "internal"})
            except Exception:
                pass

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def serve_index(self):
        try:
            data = INDEX_FILE.read_bytes()
        except OSError:
            self.send_json(500, {"ok": False, "error": "找不到 index.html，请确认它与 server.py 在同一目录。"})
            return
        self._send_bytes(200, data, "text/html; charset=utf-8")

    def api_status(self):
        s = get_settings()
        public = public_settings(s)
        bs = basalt_status(s)
        self.send_json(200, {
            "ok": True, "version": APP_VERSION, "time": iso_now(),
            "settings": public, "basalt": bs, "ai": bs, "ai_providers": ai_provider_payload(),
            "momo": {"configured": public["has_token"], "token_tail": public["token_tail"]},
            "demo_count": len(DEMO_WORDS), "article_count": len(load_articles()), "archive_count": len(load_archive()),
            "library": {"active_max": MAX_ACTIVE_ARTICLES, "archive_max": MAX_ARCHIVED_ARTICLES},
            "word_count_options": {
                "min": WORD_COUNT_MIN, "max": WORD_COUNT_MAX, "default": WORD_COUNT_DEFAULT,
                "presets": WORD_COUNT_PRESETS, "step": 5,
            },
            "word_category_options": [
                {"id": k, "label": WORD_CATEGORIES[k]["label"], "hint": WORD_CATEGORIES[k]["desc"]}
                for k in WORD_CATEGORY_KEYS
            ],
            "topics": [{"id": k, "label": v["label"]} for k, v in TOPICS.items()],
            "lengths": [{"id": k, "label": v["label"], "desc": v["desc"], "paragraphs": v["paragraphs"], "per": list(v["per"])} for k, v in LENGTHS.items()],
            "difficulties": [{"id": k, "label": v["label"], "label_en": v["label_en"], "desc": v["desc"]} for k, v in DIFFICULTIES.items()],
            "genres": [{"id": k, "label": v["label"], "desc": v["desc"]} for k, v in GENRES.items()],
            "model_tiers": [{"id": k, "label": v["label"], "desc": v["desc"]} for k, v in MODEL_TIERS.items()],
            "model_tier_resolved": {
                k: {"write_model": r["write_model"], "dict_model": r["dict_model"]}
                for k in MODEL_TIER_KEYS
                for r in [resolve_models(s, k)]
            },
        })


def running_instance_health(url: str) -> bool:
    """探测指定地址上是否已经运行着拾词服务。"""
    try:
        with urllib.request.urlopen(url + "api/health", timeout=1.0) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        return isinstance(j, dict) and j.get("service") == "wordleaf"
    except Exception:
        return False


class WordleafServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 下 SO_REUSEADDR 允许两个进程同时绑定同一端口（双开监听）；
    # 改为仅非 Windows 启用端口复用，并在绑定前主动做单实例健康检查。
    allow_reuse_address = os.name != "nt"


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Wordleaf local server")
    ap.add_argument("--port", type=int, default=int(os.environ.get("WORDLEAF_PORT", "8765")))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not SETTINGS_FILE.exists():
        save_json(SETTINGS_FILE, DEFAULT_SETTINGS)
    url = f"http://127.0.0.1:{args.port}/"
    if running_instance_health(url):
        print(f"拾词已经在运行：{url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    try:
        srv = WordleafServer((args.host, args.port), WordleafHandler)
    except OSError as e:
        # 绑定失败时再探测一次：如果就是拾词自己（例如刚好与启动过程并发），直接打开页面
        if running_instance_health(url):
            print(f"拾词已经在运行：{url}")
            if not args.no_browser:
                webbrowser.open(url)
            return
        print(f"端口 {args.port} 启动失败：{e}")
        sys.exit(1)
    print("")
    print("  拾词 · WORDLEAF  |  英语单词短文阅读器")
    print(f"  本地地址：{url}")
    print(f"  数据目录：{DATA_DIR}")
    print("  关闭此窗口即可停止服务。")
    print("")
    sys.stdout.flush()
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止拾词。")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()