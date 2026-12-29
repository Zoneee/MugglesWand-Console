"""Read console lines without keeping known password output in logs."""

import codecs
import re


_SECRET_LINE = re.compile(
    r"(?:\b(?:ap|wifi|mqtt)[ -]+pass(?:word)?\s*[:=]|\bconfig\s+(?:ap|wifi|mqtt)-pass\s+)",
    re.IGNORECASE,
)


def contains_password(line):
    return _SECRET_LINE.search(line) is not None


class ConsoleLines:
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf8")("replace")
        self.pending = ""
        self.discard = False

    def read(self, chunk):
        text = self.decoder.decode(chunk)
        *lines, tail = text.split("\n")
        if lines:
            lines[0] = self.pending + lines[0]
            if self.discard:
                lines[0] = ""
                self.discard = False
            self.pending = ""
        for line in lines:
            if line:
                yield self._safe_line(line)
        if not self.discard:
            self.pending += tail
            if len(self.pending) > 4096:
                self.pending = ""
                self.discard = True
                yield "［终端长行已省略］"

    @staticmethod
    def _safe_line(line):
        if len(line) > 4096:
            return "［终端长行已省略］"
        if contains_password(line):
            return "［终端密码内容已隐藏］"
        return line.rstrip("\r")
