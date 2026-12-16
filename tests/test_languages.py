import aiohttp
from tests.client import execute, plain
from tests.conftest import Config, acceptance


@acceptance(group="languages")
async def test_javascript_module_styles(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    snippets = {
        "commonjs": "const os = require('node:os'); console.log('ok', typeof os.platform);",
        "esm": "import os from 'node:os'; console.log('ok', typeof os.platform);",
        "top-level await": "console.log('ok', await Promise.resolve('typeof'));",
    }
    for style, code in snippets.items():
        result = await execute(client, api_url, "javascript", code, session_id=session_id)
        assert result["return_code"] == 0 and "ok" in plain(result["output"]), f"javascript {style} failed: {result}"
        print(f"Execute javascript ({style}) -> {result['output']!r}")

    result = await execute(
        client, api_url, "javascript",
        "const fs = require('node:fs'); console.log(fs.readFileSync('./sibling.txt', 'utf8').trim());",
        session_id=session_id, attachments={"sibling.txt": b"read from the session directory"},
    )
    assert result["return_code"] == 0 and "read from the session directory" in result["output"], (
        f"javascript could not read a session file through a relative path: {result}"
    )
    print(f"Execute javascript (relative path into the session dir) -> {result['output']!r}")


@acceptance(group="languages")
async def test_typescript(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    snippets = {
        "annotations": "import os from 'node:os';\nconst platform: string = os.platform();\nconsole.log('ok', platform.length > 0);",
        "commonjs": "const os = require('node:os');\ninterface Info { name: string }\nconst info: Info = { name: os.platform() };\nconsole.log('ok', info.name.length > 0);",
        # `enum` is not erasable syntax, so it only works because tsx transpiles rather
        # than relying on Node's native type stripping.
        "enum": "enum Level { Low, High }\nconsole.log('ok', Level[Level.High] === 'High');",
    }
    for style, code in snippets.items():
        result = await execute(client, api_url, "typescript", code, session_id=session_id)
        assert result["return_code"] == 0 and "ok true" in plain(result["output"]), f"typescript {style} failed: {result}"
        assert not result["files"], f"typescript {style} left files behind in the output directory: {sorted(result['files'])}"
        print(f"Execute typescript ({style}) -> {result['output']!r}")

    result = await execute(
        client, api_url, "typescript",
        "import { greeting } from './greeter.ts';\nconsole.log(greeting);",
        session_id=session_id, attachments={"greeter.ts": b"export const greeting: string = 'imported from the session';"},
    )
    assert result["return_code"] == 0 and "imported from the session" in result["output"], (
        f"typescript could not import a session module through a relative specifier: {result}"
    )
    print(f"Execute typescript (relative import from the session dir) -> {result['output']!r}")


# The five languages that compile before they run, each through its own /executors/*.sh.
# `java` has to declare `Main`, because java.sh writes /tmp/Main.java and runs `java -cp /tmp Main`.
_COMPILED_HELLO: dict[str, str] = {
    "c": '#include <stdio.h>\nint main(void) { printf("harness-ok\\n"); return 0; }',
    "cpp": '#include <iostream>\nint main() { std::cout << "harness-ok" << std::endl; return 0; }',
    "java": 'public class Main { public static void main(String[] args) { System.out.println("harness-ok"); } }',
    "csharp": 'System.Console.WriteLine("harness-ok");',
    "rust": 'fn main() { println!("harness-ok"); }',
}


_COMPILED_BROKEN: dict[str, str] = {
    "c": "int main(void) { return no_such_symbol_here; }",
    "cpp": "int main() { std::cout << no_such_symbol_here; }",  # no <iostream> either
    "java": 'public class Main { public static void main(String[] args) { int x = "not an int"; } }',
    "csharp": 'int x = "not an int";',
    "rust": 'fn main() { let x: i32 = "not an int"; }',
}


@acceptance(group="languages", timeout=300.0)
async def test_compiled_languages(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """Every compiled language runs a hello world and leaves the session untouched.

    The second half matters as much as the first: each executor compiles into /tmp, which is
    a per-run tmpfs, so a toolchain that starts writing into the output directory would
    return its build noise to the caller as attachments. That is the regression d786243 fixed
    for C# and 89dc6b3 fixed for TypeScript, and nothing has watched for it since.
    """
    failures = []
    for language, code in _COMPILED_HELLO.items():
        result = await execute(client, api_url, language, code, session_id=session_id)
        output = plain(result["output"])
        print(f"Execute {language} (hello world) -> return_code={result['return_code']} output={output!r} "
              f"files={sorted(result['files'])}")
        if result["return_code"] != 0 or "harness-ok" not in output:
            failures.append(f"{language}: return_code={result['return_code']} output={output!r}")
        elif result["files"]:
            failures.append(f"{language}: left files in the output directory: {sorted(result['files'])}")
    assert not failures, "Compiled languages that did not run cleanly:\n  " + "\n  ".join(failures)


@acceptance(group="languages", timeout=300.0)
async def test_compiled_language_errors(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """A compile error must fail the run and surface the compiler's diagnostics.

    Every executor script runs under `set -e`, so a non-zero compiler exit has to abort the
    script rather than fall through to running a stale binary from a previous step.
    """
    failures = []
    for language, code in _COMPILED_BROKEN.items():
        result = await execute(client, api_url, language, code, session_id=session_id)
        output = plain(result["output"])
        print(f"Execute {language} (compile error) -> return_code={result['return_code']} "
              f"output={output[:120]!r}")
        if result["return_code"] == 0:
            failures.append(f"{language}: a compile error exited 0")
        elif "error" not in output.lower():
            failures.append(f"{language}: no diagnostics in the output: {output!r}")
    assert not failures, "Compile errors that were not reported properly:\n  " + "\n  ".join(failures)


@acceptance(group="languages")
async def test_typescript_rejects_top_level_await(client: aiohttp.ClientSession, api_url: str, cfg: Config, session_id: str) -> None:
    """typescript runs as CommonJS, so top-level await is not available to it (README).

    `javascript` accepts the same code - check_javascript_module_styles covers that - and the
    asymmetry is the documented trade: --input-type=module would buy top-level await at the
    cost of `require`.
    """
    code = "console.log('ok', await Promise.resolve('x'));"
    result = await execute(client, api_url, "typescript", code, session_id=session_id)
    output = plain(result["output"])
    print(f"Execute typescript (top-level await) -> return_code={result['return_code']} output={output[:200]!r}")
    assert result["return_code"] != 0, (
        f"typescript accepted top-level await, which the README documents as unsupported: {output!r}"
    )
    assert "await" in output.lower(), f"Expected a diagnostic mentioning await, got: {output!r}"
