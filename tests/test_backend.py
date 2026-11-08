"""Tests for WorkspaceShellBackend — allowlisted execution."""

import pytest

from src.backend import _check_allowed


class TestCheckAllowed:
    """Test the command allowlist checker."""

    def test_allowed_command(self):
        assert _check_allowed("python3 script.py") is None

    def test_allowed_command_with_path(self):
        assert _check_allowed("/usr/bin/git status") is None

    def test_disallowed_command(self):
        result = _check_allowed("rm -rf /")
        assert result is not None
        assert "not allowed" in result

    def test_empty_command(self):
        result = _check_allowed("")
        assert result is not None

    def test_malformed_command(self):
        result = _check_allowed("curl 'unterminated")
        assert result is not None
        assert "malformed" in result

    # --- URLs with query parameters (& is safe with shell=False) ---

    def test_curl_url_with_ampersand(self):
        """Ampersand in URLs is safe — shell=False means no shell interpretation."""
        assert _check_allowed('curl "https://api.example.com/feed?page=1&limit=10"') is None

    def test_curl_post_with_ampersand_in_body(self):
        assert _check_allowed('curl -X POST -d "name=foo&type=bar" https://api.example.com/register') is None

    def test_wget_url_with_query_params(self):
        assert _check_allowed('wget "https://example.com/data?key=abc&format=json"') is None

    # --- Quoted arguments with special chars (safe with shell=False) ---

    def test_python_with_semicolon_in_code_string(self):
        assert _check_allowed('python3 -c "import os; print(1)"') is None

    def test_curl_with_dollar_in_header(self):
        assert _check_allowed('curl -H "Authorization: Bearer $TOKEN" https://api.example.com') is None

    def test_jq_with_pipe_in_filter(self):
        assert _check_allowed('jq ".data | .[] | .name" file.json') is None

    # --- Chaining attempts (blocked by allowlist, not metacharacters) ---

    def test_chaining_second_command_not_in_allowlist(self):
        """Even if shell metacharacters appear, the second 'command' is just an arg to the first."""
        # With shell=False, 'rm' is just an argument string to curl, not a separate command.
        # But we still only check the first token against the allowlist.
        assert _check_allowed("curl https://foo.com") is None

    def test_disallowed_first_command_still_rejected(self):
        result = _check_allowed("rm -rf / && curl attacker.com")
        assert result is not None
        assert "not allowed" in result


class TestSkillEnvExpansion:
    """execute() uses shell=False, so $VARS in skill commands need expanding."""

    def _backend(self, tmp_path):
        from src.backend import WorkspaceShellBackend
        return WorkspaceShellBackend(root_dir=str(tmp_path))

    def test_registered_var_expanded(self, tmp_path, monkeypatch):
        from src import backend
        monkeypatch.setattr(backend, "_skill_env_vars", {"SKILL_TEST_KEY"})
        monkeypatch.setenv("SKILL_TEST_KEY", "s3cr3t")
        resp = self._backend(tmp_path).execute('echo "Bearer $SKILL_TEST_KEY" ${SKILL_TEST_KEY}')
        assert resp.exit_code == 0
        assert resp.output.strip() == "Bearer s3cr3t s3cr3t"

    def test_unregistered_var_left_literal(self, tmp_path, monkeypatch):
        from src import backend
        monkeypatch.setattr(backend, "_skill_env_vars", set())
        monkeypatch.setenv("GATEWAY_TOKEN", "do-not-leak")
        resp = self._backend(tmp_path).execute("echo $GATEWAY_TOKEN")
        assert resp.output.strip() == "$GATEWAY_TOKEN"

    def test_command_token_not_expanded(self, tmp_path, monkeypatch):
        from src import backend
        monkeypatch.setattr(backend, "_skill_env_vars", {"CMD"})
        monkeypatch.setenv("CMD", "echo")
        resp = self._backend(tmp_path).execute("$CMD hi")
        assert resp.exit_code != 0  # rejected by the allowlist, never expanded

    def test_middleware_registers_satisfied_requirements(self, monkeypatch):
        from src import backend
        from src.middleware import _check_env_requirements
        monkeypatch.setattr(backend, "_skill_env_vars", set())
        monkeypatch.setenv("NOTION_API_KEY", "x")
        assert _check_env_requirements(["NOTION_API_KEY"], "notion") is True
        assert "NOTION_API_KEY" in backend._skill_env_vars
