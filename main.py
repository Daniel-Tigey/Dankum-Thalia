#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dankum —— 一门独立的编程语言。

Dankum 有自己的语句与关键字，本文件是它的完整实现：
    1. 规范化源码（BOM、换行、`#!/usr/bin/dankum` 指令行）
    2. 语法翻译：把 Dankum 语句改写为等价的 Python（行号保持不变）
    3. 解析（词法 / 语法 / 语义检查，复用 CPython 编译器作为语法后端）
    4. 执行（独立模块命名空间，`__name__ == "__main__"`）
    5. 错误定位（文件:行:列 + 源码片段 + 指示符）
    6. 命令行入口（运行、语法检查、查看翻译后的 Python 代码）

Dankum 语法速查:
    output(值)             输出，例如 output("你好")
    input("提示")          输入（Python 内建同名函数）
    obinput("提示")        获取输入；没有输入（EOF）时返回空字符串 ""
    stop(毫秒)             暂停程序指定毫秒数（1000 = 1 秒）
    DNT()                  空语句，什么也不做（类似 Python 的 pass）
    if(条件):              条件判断，与 Python 的 if 相同
    elseif(条件):          否则如果 → elif
    else:                  否则
    custom 名(参数):       定义函数 → def；用 return 返回值
    turn(0):               无限循环（用 break 退出）
    turn(3):               循环 3 次
    turn(条件):            当条件成立时循环
    turnto(条件):          循环直到条件成立
    break / continue       退出循环 / 跳过本次循环
    turn_index             循环内特殊变量：当前是第几次循环（从 0 开始）
                           每个循环独立归零；循环外不可用；嵌套时内层优先

    说明：所有 turn/turnto 循环内都自动提供 turn_index，实现上统一翻译为
         for turn_index in ...，遵循 Python 的作用域（循环结束后 turn_index
         保留最后一次的值；嵌套时内层会暂时覆盖外层，建议用别的变量名避免混淆）。

用法:
    python main.py                         # 打开 Dankum 编辑器窗口
    python main.py program.dk              # 运行 Dankum 程序
    python main.py program.dk arg1 arg2    # 带参数运行
    python main.py --check program.dk      # 只做语法检查
    python main.py --show program.dk       # 输出翻译后的 Python 源码
    python main.py -c 'output("hi")'       # 直接执行一段 Dankum 代码
    python main.py --version

（编辑器本体是 dankum.py；`python main.py` 不带参数时也会直接打开它。）
"""

import argparse
import ast
import io
import re
import subprocess
import sys
import time
import tokenize
import types
from pathlib import Path

LANGUAGE = "Dankum"
VERSION = "1.0.0"
EXTENSION = ".dk"

SHEBANG = re.compile(r"^#!.*\bdankum\b.*$", re.IGNORECASE)


# --------------------------------------------------------------------------
# 1. 源码规范化
# --------------------------------------------------------------------------
def normalize(source: str) -> str:
    """把任意来源的 Dankum 源码规范化为标准形式。"""
    if source.startswith("\ufeff"):
        source = source[1:]
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    lines = source.split("\n")
    if lines and SHEBANG.match(lines[0]):
        lines[0] = ""          # 指令行不参与解析，但保留行号
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 2. 语法翻译（Dankum → Python）
# --------------------------------------------------------------------------
LOOP_VAR = "_dk_n"

# 这些关键字后面的名字是“定义”，不是语句，不能被当作 Dankum 调用翻译
_DEFINE_AFTER = {"def", "class", "import", "as", "custom"}

_SKIP_TOKENS = {
    tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
    tokenize.ENCODING, tokenize.COMMENT, tokenize.ENDMARKER,
}


def obinput(prompt=""):
    """Dankum 内建：读取一行输入；没有输入（EOF）时返回空字符串。"""
    try:
        return input(prompt)
    except EOFError:
        return ""


def _dk_while(cond):
    """生成器：只要 cond(i) 为真就依次产出 0, 1, 2, ...，用于驱动 turn/turnto。

    条件通过参数 i 拿到“当前循环次数”（因为 for 给 turn_index 赋值发生在
    产出之后，条件求值时 turn_index 还没更新，所以条件里的 turn_index 会被
    翻译器重命名为这里的参数 i）。循环体里的 turn_index 仍由 for 目标提供。
    """
    i = 0
    while cond(i):
        yield i
        i += 1


def _dk_stop(ms):
    """Dankum 内建：暂停 ms 毫秒。"""
    time.sleep(ms / 1000.0)


def _dk_dnt():
    """Dankum 内建：空语句（类似 pass），返回 None。"""
    return None


def _slice(source, start, end):
    """按 tokenize 的 (row, col) 坐标截取源码片段。"""
    lines = source.split("\n")
    (row1, col1), (row2, col2) = start, end
    if row1 == row2:
        return lines[row1 - 1][col1:col2]
    parts = [lines[row1 - 1][col1:]]
    parts.extend(lines[row1:row2 - 1])
    parts.append(lines[row2 - 1][:col2])
    return "\n".join(parts)


def _statement_starts(tokens):
    """返回 {token 下标: True}，表示该 token 是某个物理行的第一个有效 token。"""
    starts, seen, depth = {}, set(), 0
    for index, tok in enumerate(tokens):
        if tok.type in _SKIP_TOKENS:
            continue
        row = tok.start[0]
        if depth == 0 and row not in seen:
            seen.add(row)
            starts[index] = True
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
            elif tok.string in ")]}":
                depth = max(0, depth - 1)
    return starts


def _next_is_call(tokens, index):
    """该 token 后面紧跟 '(' 吗？"""
    return (index + 1 < len(tokens)
            and tokens[index + 1].type == tokenize.OP
            and tokens[index + 1].string == "(")


def _matching_paren(tokens, open_index):
    """从左括号的下标开始，返回匹配的右括号下标；找不到返回 None。"""
    depth = 0
    for index in range(open_index, len(tokens)):
        tok = tokens[index]
        if tok.type != tokenize.OP:
            continue
        if tok.string == "(":
            depth += 1
        elif tok.string == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _loop_header(name, arg, position):
    """把 turn()/turnto() 的参数翻译成循环头（不含行尾冒号）。

    所有循环统一用 for turn_index in ... 驱动，循环体里自动可用 turn_index
    （从 0 开始的循环次数），且 continue 推进、break 停止，无需改写循环体。

    关键：循环条件是在 for 给 turn_index 赋值“之前”求值的，所以条件里出现
    的 turn_index 必须改写成循环计数器参数 _dk_loop_i，否则会读到上一轮的
    残留值或直接 NameError。循环体里的 turn_index 不受影响（由 for 目标赋值）。
    """
    arg = arg.strip()
    if not arg:
        exc = SyntaxError("%s() 需要一个参数" % name)
        exc.lineno, exc.offset = position[0], position[1] + 1
        raise exc

    cond_arg = re.sub(r"\bturn_index\b", "_dk_loop_i", arg)

    if name == "turnto":
        return "for turn_index in _dk_while(lambda _dk_loop_i: not (" + cond_arg + "))"

    try:
        value = ast.literal_eval(arg)
    except (ValueError, SyntaxError, MemoryError):
        return "for turn_index in _dk_while(lambda _dk_loop_i: (" + cond_arg + "))"

    if isinstance(value, bool):            # bool 是 int 的子类，必须先判断
        cond = "True" if value else "False"
        return "for turn_index in _dk_while(lambda _dk_loop_i: %s)" % cond
    if isinstance(value, int):
        if value == 0:
            return "for turn_index in _dk_while(lambda _dk_loop_i: True)"
        return "for turn_index in range(%d)" % value
    return "for turn_index in _dk_while(lambda _dk_loop_i: (" + cond_arg + "))"


def _rewrite(source):
    """把 Dankum 专有语法逐 token 改写为 Python，行号始终保持不变。"""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return source

    starts = _statement_starts(tokens)
    lines = source.split("\n")
    edits = []      # (行, 起始列, 结束列, 新文本)

    for index, tok in enumerate(tokens):
        if tok.type != tokenize.NAME:
            continue
        name = tok.string
        prev = tokens[index - 1] if index > 0 else None
        at_start = index in starts

        # output(...) / obinput(...) / stop(...) / DNT(...) 可以在任意位置出现
        if name in ("output", "obinput", "stop", "DNT") and _next_is_call(tokens, index):
            if prev is not None and prev.type == tokenize.NAME and prev.string in _DEFINE_AFTER:
                continue
            if prev is not None and prev.type == tokenize.OP and prev.string == ".":
                continue
            target = {
                "output": "print",
                "obinput": "obinput",
                "stop": "_dk_stop",
                "DNT": "_dk_dnt",
            }[name]
            edits.append((tok.start[0], tok.start[1], tok.end[1], target))
            continue

        if not at_start:
            continue

        if name == "elseif":
            edits.append((tok.start[0], tok.start[1], tok.end[1], "elif"))
            continue

        if name == "custom":
            edits.append((tok.start[0], tok.start[1], tok.end[1], "def"))
            continue

        if name in ("turn", "turnto") and _next_is_call(tokens, index):
            close_index = _matching_paren(tokens, index + 1)
            if close_index is None:
                continue
            close_tok = tokens[close_index]
            arg = _slice(source, tokens[index + 1].end, close_tok.start)
            header = _loop_header(name, arg, tok.start)
            if close_tok.end[0] == tok.start[0]:
                # 参数与关键字在同一行：整体替换为循环头
                edits.append((tok.start[0], tok.start[1], close_tok.end[1], header))
            else:
                # 参数跨行：把循环头补到首行末尾，组内各行清空（行号不变）
                tail = lines[close_tok.end[0] - 1][close_tok.end[1]:]
                edits.append((tok.start[0], tok.start[1], len(lines[tok.start[0] - 1]),
                              header + tail))
                for row in range(tok.start[0] + 1, close_tok.end[0] + 1):
                    edits.append((row, 0, len(lines[row - 1]), ""))

    if not edits:
        return source

    for row, start_col, end_col, text in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        line = lines[row - 1]
        lines[row - 1] = line[:start_col] + text + line[end_col:]
    return "\n".join(lines)


def transpile(source: str) -> str:
    """Dankum 源码 → 等价的 Python 源码（供 --show 查看/调试）。"""
    return _rewrite(normalize(source))


# --------------------------------------------------------------------------
# 3. 解析
# --------------------------------------------------------------------------
def parse_source(source: str, filename: str = "<dankum>"):
    """解析 Dankum 源码，返回可执行的 code object；语法错误抛 SyntaxError。"""
    return compile(transpile(source), filename, "exec", dont_inherit=True)


def check_source(source: str, filename: str = "<dankum>"):
    """只做语法检查，返回 (是否通过, SyntaxError 或 None)。"""
    try:
        parse_source(source, filename)
        return True, None
    except SyntaxError as exc:
        return False, exc


# --------------------------------------------------------------------------
# 4. 错误定位
# --------------------------------------------------------------------------
def format_syntax_error(exc: SyntaxError, source: str, filename: str) -> str:
    lineno = exc.lineno or 0
    offset = exc.offset or 0
    header = "%s:%d:%d: 语法错误: %s" % (filename, lineno, offset, exc.msg or "无法解析")
    lines = normalize(source).split("\n")
    if 1 <= lineno <= len(lines):
        line = lines[lineno - 1]
        pointer = " " * max(0, offset - 1) + "^"
        return "%s\n    %s\n    %s" % (header, line, pointer)
    return header


# --------------------------------------------------------------------------
# 5. 执行
# --------------------------------------------------------------------------
def execute(source: str, filename: str = "<dankum>", argv=None):
    """在独立的 __main__ 模块中执行 Dankum 源码。"""
    code = parse_source(source, filename)

    module = types.ModuleType("__main__")
    module.__file__ = filename
    module.__package__ = None
    module.__spec__ = None
    module.__dict__["obinput"] = obinput
    module.__dict__["_dk_while"] = _dk_while
    module.__dict__["_dk_stop"] = _dk_stop
    module.__dict__["_dk_dnt"] = _dk_dnt

    saved_argv = sys.argv
    sys.argv = [filename] + list(argv or [])

    added_dir = None
    if filename not in ("<dankum>", "<string>"):
        parent = str(Path(filename).resolve().parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
            added_dir = parent

    try:
        exec(code, module.__dict__)
    finally:
        sys.argv = saved_argv
        if added_dir:
            try:
                sys.path.remove(added_dir)
            except ValueError:
                pass


def run_file(path: str, argv=None) -> int:
    """运行一个 Dankum 文件，返回退出码。"""
    target = Path(path)
    source = target.read_text(encoding="utf-8-sig")
    try:
        execute(source, str(target.resolve()), argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    return 0


# --------------------------------------------------------------------------
# 6. 命令行入口
# --------------------------------------------------------------------------
def launch_editor():
    """打开 Dankum 编辑器窗口；找不到编辑器时返回 None。"""
    editor = Path(__file__).resolve().parent / "dankum.py"
    if not editor.is_file():
        return None
    print("正在打开 Dankum 编辑器……")
    return subprocess.call([sys.executable, str(editor)])


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    parser = argparse.ArgumentParser(
        prog="dankum",
        description="%s %s —— 独立的编程语言（解析为 Python 执行）" % (LANGUAGE, VERSION),
    )
    parser.add_argument("file", nargs="?", help="要运行的 .dk 文件")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="传给程序的参数")
    parser.add_argument("-c", "--code", help="直接执行一段 Dankum 代码")
    parser.add_argument("--check", action="store_true", help="只做语法检查")
    parser.add_argument("--show", action="store_true", help="输出解析后的 Python 源码")
    parser.add_argument("--version", action="version", version="%s %s" % (LANGUAGE, VERSION))
    ns = parser.parse_args(argv)

    # 直接执行代码片段
    if ns.code is not None:
        try:
            if ns.show:
                print(transpile(ns.code))
            elif ns.check:
                ok, exc = check_source(ns.code, "<string>")
                if ok:
                    print("语法检查通过")
                else:
                    print(format_syntax_error(exc, ns.code, "<string>"), file=sys.stderr)
                    return 1
            else:
                execute(ns.code, "<string>", ns.args)
        except SyntaxError as exc:
            print(format_syntax_error(exc, ns.code, "<string>"), file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
        return 0

    if not ns.file:
        code = launch_editor()
        if code is None:
            parser.print_help()
            return 2
        return code

    target = Path(ns.file)
    if not target.is_file():
        print("错误: 找不到文件 %s" % target, file=sys.stderr)
        return 2

    try:
        source = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        print("错误: 无法读取 %s（%s）" % (target, exc), file=sys.stderr)
        return 2

    if ns.show:
        print(transpile(source), end="" if source.endswith("\n") else "\n")
        return 0

    if ns.check:
        ok, exc = check_source(source, str(target))
        if ok:
            print("语法检查通过: %s" % target)
            return 0
        print(format_syntax_error(exc, source, str(target)), file=sys.stderr)
        return 1

    try:
        return run_file(str(target), ns.args)
    except SyntaxError as exc:
        print(format_syntax_error(exc, source, str(target)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
