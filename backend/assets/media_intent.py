"""Requested media work for tool preloading; capability search remains available to other turns."""
import re

_CLAUSE = re.compile(r"[，,。.!！?？;；\n]+")
_INFORMATIONAL = re.compile(
    r"解释|什么是|是什么|怎么|如何|怎样|原理|"
    r"\b(?:explain|what (?:is|are)|how (?:does|do|to))\b|"
    r"giải thích|là gì"
)
_CAPABILITY = re.compile(
    r"档位|(?:可用|支持|有哪些|当前|现在|能用).{0,18}(?:模型|时长|参数|分辨率)|"
    r"(?:模型|时长|参数|分辨率).{0,16}(?:可用|支持|有哪些|上限)|"
    r"\b(?:available|supported|selected|current)\b.{0,56}\b(?:models?|tiers?|parameters?|resolutions?)\b|"
    r"\b(?:models?|tiers?|parameters?|resolutions?)\b.{0,56}\b(?:available|supported|selected)\b"
)
_NEGATION = re.compile(
    r"(?:不要|别|不用|无需|不必|不需要|禁止|不允许)(?:再|另外|重新|继续|你|帮我|给我|加|添加|进行)*$|"
    r"\b(?:without|no|do not|don't|never|no need to)(?: (?:add|adding|any|to|please))*\s*$|"
    r"không (?:cần )?$"
)
# Elliptical requests such as “给我做一个，15秒短视频” carry their object into the next clause.
_OPEN_OBJECT = re.compile(r"(?:个|条|张|段|份)\s*$|\b(?:a|an|one)\s*$")
_FILE = re.compile(r"视频|成片|成品|图片|文件|海报|\b(?:it|videos?|clips?|images?|files?|pictures?|posters?)\b")
_SEND = re.compile(r"重发|再发|再.{0,3}发|发给我|发我|发一下|传给我|\bresend\b|\b(?:send|show|share)\b(?=.{0,40}\bagain\b)")
_SHORT_DELIVERY = re.compile(
    r"(?:请|麻烦)?(?:重发|再发)(?:一[次遍份]|给我)?[吧 ]*|"
    r"(?:上一[个条份张部段]|刚才的|之前的)(?:视频|成片|成品|图片|文件)"
)
_DECLINE = re.compile(r"^\s*(?:请|麻烦|先)?(?:不要|别|不用|无需|不必|禁止)(?:把|将)")


def requests_redelivery(text: str) -> bool:
    for clause in _CLAUSE.split(text):
        if _SHORT_DELIVERY.fullmatch(clause.strip()):
            return True
        if _FILE.search(clause) and not _DECLINE.search(clause) and affirmed(clause, _SEND):
            return True
    return False


def affirmed(text: str, terms: re.Pattern[str]) -> bool:
    return any(not _NEGATION.search(text, max(0, term.start() - 64), term.start())
               for term in terms.finditer(text))


def requests_media_work(text: str, subject: re.Pattern[str], actions: re.Pattern[str]) -> bool:
    previous = ""
    for clause in _CLAUSE.split(text):
        if subject.search(clause):
            if _CAPABILITY.search(clause):
                return True
            request = previous + clause if _OPEN_OBJECT.search(previous) else clause
            if not _INFORMATIONAL.search(request) and affirmed(request, actions):
                return True
        previous = clause
    return False
