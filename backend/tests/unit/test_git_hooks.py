"""提交前钩子 (backend/scripts/git_hooks/pre_commit.py) 的规则

钩子要拦两类东西: 暂存的 Python 文件没过 ruff; 暂存内容里有本地配置 / 私钥 / 像是密钥的字符串。
同时不能把正常的模板文件、公钥和测试里的假数据当成问题。
"""

from __future__ import annotations

import subprocess

import pytest

from scripts.git_hooks import pre_commit


class TestSecretScan:
    @pytest.mark.parametrize(
        "path",
        ["backend/.env", ".env", "deploy/.env.production", "config/.env.local"],
    )
    def test_local_env_files_are_rejected(self, path):
        assert any("本地配置文件" in f.reason for f in pre_commit.scan_file(path, b"SECRET_KEY=x\n"))

    @pytest.mark.parametrize(
        "path", ["backend/.env.example", ".env.example", "deploy/env.example", "config/settings.sample"]
    )
    def test_env_templates_are_allowed(self, path):
        assert pre_commit.scan_file(path, b"SECRET_KEY=change-this-in-production\n") == []

    @pytest.mark.parametrize("path", ["certs/server.pem", "certs/server.key", "keys/id_ed25519", "bundle.pfx"])
    def test_private_key_files_are_rejected_by_name(self, path):
        assert any("私钥" in f.reason for f in pre_commit.scan_file(path, b""))

    @pytest.mark.parametrize("path", ["certs/id_ed25519.pub", "app/core/security.py", "docs/operations.md"])
    def test_public_keys_and_normal_files_pass(self, path):
        assert pre_commit.scan_file(path, b"just text\n") == []

    @pytest.mark.parametrize(
        "label, sample",
        [
            ("PEM 私钥", "-----BEGIN RSA PRIVATE KEY-----\nMIIEow..."),
            ("AWS Access Key", "aws_access_key_id = AKIAIOSFODNN7EXAMPLE"),
            # 假 key 用一眼能看出来的字面量: GitHub 的密钥推送保护按格式识别 (sk- 加 32 位十六进制), 太像真的会被拒收
            ("OpenAI 风格", "DEEPSEEK_API_KEY=sk-FAKE-not-a-real-key-for-tests-only-0000"),
            ("GitHub Token", "token = ghp_16C7e42F292c6912E7710c838347Ae178B4a"),
            (
                "JWT",
                "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            ),
            ("webhook 令牌", "url = https://x/api/v1/integration/webhook/whk_abcdefghijklmnop0123"),
        ],
    )
    def test_secret_looking_content_is_rejected(self, label, sample):
        findings = pre_commit.scan_file("deploy/config.yml", sample.encode())
        assert len(findings) == 1 and label in findings[0].reason, findings

    def test_the_report_does_not_echo_the_whole_secret(self):
        secret = "sk-" + "a1B2c3D4e5F6" * 5
        (finding,) = pre_commit.scan_file("deploy/config.yml", ("key: %s" % secret).encode())
        assert secret[:12] in finding.reason and secret not in finding.reason

    def test_test_data_is_exempt(self):
        """测试本来就要构造各种令牌 / 密钥: tests 目录里的不算"""
        assert pre_commit.scan_file("backend/tests/unit/test_security.py", b"token = 'sk-" + b"x" * 40 + b"'") == []

    def test_binary_files_are_not_content_scanned(self):
        assert pre_commit.scan_file("assets/logo.png", b"\x89PNG\r\n\x1a\n\x00\x00sk-" + b"\x00" * 64) == []

    def test_placeholder_values_and_short_strings_pass(self):
        benign = (
            "SECRET_KEY=change-this-in-production\n"
            "DATABASE_URL=postgresql+asyncpg://rag_user:rag_dev_password@postgres:5432/rag_system\n"
            "  - DEEPSEEK_API_KEY=${DEEPSEEK_API_KEY:-}\n"
            "whk_  # 令牌前缀的文档说明\n"
        )
        assert pre_commit.scan_file("docker-compose.yml", benign.encode()) == []
        assert pre_commit.scan_file("docs/operations.md", ("```\n" + benign + "```\n").encode()) == []


class TestLint:
    def test_no_python_files_means_nothing_to_do(self):
        assert pre_commit.lint([]) == []

    def test_ruff_is_available_in_the_dev_environment(self):
        assert pre_commit.find_ruff() is not None, "开发依赖里应该有 ruff (backend/requirements-dev.txt)"

    def test_hook_script_itself_passes_its_own_lint(self):
        ruff = pre_commit.find_ruff()
        if ruff is None:
            pytest.skip("ruff 没有安装")
        for args in (["check"], ["format", "--check"]):
            proc = subprocess.run(
                [ruff, *args, "--config", "pyproject.toml", "backend/scripts/git_hooks/pre_commit.py"],
                cwd=str(pre_commit.REPO_ROOT),
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr


class TestHookEndToEnd:
    """在仓库里真的暂存一个文件, 跑一遍钩子入口, 再还原暂存区"""

    @pytest.fixture
    def scratch(self):
        path = pre_commit.REPO_ROOT / "backend" / "_hook_scratch_probe.txt"
        yield path
        path.unlink(missing_ok=True)
        subprocess.run(["git", "restore", "--staged", str(path)], cwd=str(pre_commit.REPO_ROOT), check=False)

    def _stage(self, path, content: bytes):
        path.write_bytes(content)
        subprocess.run(["git", "add", "--intent-to-add", str(path)], cwd=str(pre_commit.REPO_ROOT), check=True)
        subprocess.run(["git", "add", str(path)], cwd=str(pre_commit.REPO_ROOT), check=True)

    def test_a_staged_secret_blocks_the_commit(self, scratch):
        self._stage(scratch, b"DEEPSEEK_API_KEY=sk-FAKE-not-a-real-key-for-tests-only-0000\n")
        assert pre_commit.main([]) == 1

    def test_a_clean_file_passes(self, scratch):
        self._stage(scratch, b"nothing secret here\n")
        assert pre_commit.main([]) == 0


def test_hook_is_executable_in_the_index():
    out = subprocess.run(
        ["git", "ls-files", "-s", ".githooks/pre-commit"], cwd=str(pre_commit.REPO_ROOT), capture_output=True, text=True
    ).stdout
    assert out.startswith("100755"), out


def test_hook_script_has_lf_line_endings():
    data = (pre_commit.REPO_ROOT / ".githooks" / "pre-commit").read_bytes()
    assert b"\r\n" not in data, "钩子脚本是 CRLF: bash 会报 bad interpreter"
    assert data.startswith(b"#!/usr/bin/env bash")
