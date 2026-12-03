"""Describe a narrow Git push grammar. Never invoke Git, resolve refs, or echo operands."""
from __future__ import annotations

import re

_PREFIX = re.compile(r'^[ \t]*git[ \t]+push(?=$|[ \t\r\n])')
_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,199}\Z', re.ASCII)
_REMOTE = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,79}\Z', re.ASCII)
_BRANCH_LABELS = {'main', 'master', 'trunk', 'develop', 'dev'}
_FLAGS = {
    '-n': 'dry', '--dry-run': 'dry', '-u': 'track', '--set-upstream': 'track',
    '-f': 'force', '--force': 'force', '--force-with-lease': 'lease',
    '-d': 'delete', '--delete': 'delete', '--all': 'all', '--tags': 'tags',
    '--mirror': 'mirror', '--prune': 'prune',
}
_UNKNOWN = '含未识别的参数、地址或组合语法，不能当成一次普通推送。请核对原生请求；仓库、影响范围和执行结果均未核实。'


def _simple_ref(s):
    return bool(_REF.fullmatch(s) and '..' not in s and '//' not in s
                and not s.endswith(('/', '.', '.lock')) and
                (not s.startswith('refs/') or s.startswith(('refs/heads/', 'refs/tags/'))))


def explain_push(line, outside=False):
    """Return fixed-vocabulary facts about requested syntax, not authority or an outcome."""
    if not isinstance(line, str) or not _PREFIX.match(line[:96]):
        return None
    def note(title, text):
        if outside:
            text += ' 此请求还标明要在沙箱外运行。'
        return {'title': title, 'text': text}
    def unknown():
        return note('推送命令需要人工核对', _UNKNOWN)

    if (len(line) > 2048 or not line.isascii() or
            any(ord(ch) < 32 and ch != '\t' for ch in line)):
        return unknown()
    flags, operands = set(), []
    for token in line.split()[2:]:
        if token in _FLAGS:
            flags.add(_FLAGS[token])
        elif token.startswith('-'):
            return unknown()
        else:
            operands.append(token)
    if len(operands) > 2:
        return unknown()
    remote = operands[0] if operands else ''
    if remote and not _REMOTE.fullmatch(remote):
        return unknown()  # URLs, local paths, aliases with shell syntax
    ref = operands[1] if len(operands) == 2 else ''
    dest = ''
    if ref:
        if ref.startswith('+'):
            flags.add('force')
            ref = ref[1:]
            if not ref:
                return unknown()
        if ':' in ref:
            src, _, dest = ref.partition(':')
            if not _simple_ref(dest) or (src and not _simple_ref(src)):
                return unknown()
            if not src:
                flags.add('delete')
        elif _simple_ref(ref):
            dest = ref
        else:
            return unknown()

    # Explicit options describe intent; dependent config, hooks, current SHA,
    # the identity behind an alias, and actual server outcome remain unknown.
    if 'mirror' in flags:
        action = '镜像同步多个引用，可能覆盖或删除远端已有内容'
    elif 'prune' in flags:
        action = '更新远端引用，并可能清理没有对应来源的引用'
    elif 'delete' in flags:
        action = '删除远端引用'
    elif 'force' in flags:
        action = '强制更新远端引用，可能覆盖远端已有提交'
    elif 'lease' in flags:
        action = '在远端仍符合 Git 预期时强制更新，仍可能覆盖已有提交'
    elif flags & {'all', 'tags'}:
        action = '更新多个分支或标签'
    else:
        action = '把本地提交或标签发送给远端，尝试更新其引用'
    if flags & {'all', 'tags'} and not action.startswith('更新多个'):
        action += '；范围可能涉及多个分支或标签'

    target = ('目标别名：' + remote + '。' if remote in {'origin', 'upstream'} else
              '远端由本地 Git 配置决定。' if not remote else '命令指定了目标名，未回显其内容。')
    if dest:
        label = dest.removeprefix('refs/heads/').removeprefix('refs/tags/')
        if dest.startswith('refs/tags/'):
            target += '目标是显式指定的标签。'
        elif label in _BRANCH_LABELS:
            target += '显式目标名：' + label + '。'
        else:
            target += '引用名称已省略。'
    elif not (flags & {'mirror', 'all', 'tags'}):
        target += '具体引用仍取决于 Git 配置。'
    if 'track' in flags:
        target += '命令还请求设置上游跟踪关系。'
    if 'dry' in flags:
        return note('预演 Git 推送', '预演「' + action + '」，不会提交这次远端引用更新；仍可能连接远端或触发本地钩子。'
                    + target + '实际仓库、提交和执行结果未核实。')
    return note('Git 推送意图', '请求' + action + '。' + target + '实际仓库、提交和执行结果未核实。')
