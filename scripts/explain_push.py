#!/usr/bin/env python
"""Explain one pasted line locally. Stdin only: nothing is executed or saved."""
import sys

sys.dont_write_bytecode = True
from runner.push_note import explain_push


def main():
    if sys.stdin.isatty():
        print('请粘贴一行 git push 命令，仅解释，不执行：', file=sys.stderr)
    raw = sys.stdin.buffer.readline(8193)
    line = raw.decode('utf-8', 'replace').rstrip('\r\n')
    note = explain_push(line)
    if not note:
        print('未识别为直接的 git push；没有执行命令。')
        return 1
    print(note['title'] + '：' + note['text'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
