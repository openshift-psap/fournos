"""CLI surface wiring — specs/fournos-cli.allium surface FournosCli.

Verifies the argparse boundary matches the surface's provides contract
(single-job get, watch flags) and the config file contract
(~/.config/fournos/fournos-cli.yaml with owner, namespace, kubeconfig keys).
"""

from __future__ import annotations

from pathlib import Path

from kubernetes.client import ApiException

from fournos.cli.commands import parse_ref, resolve_fjob_name
from fournos.cli.main import (
    DEFAULT_CONFIG_FILE,
    _api_error,
    _build_invocation,
    _load_config_file,
    build_parser,
)
from fournos.cli.model import CommandFailed, FailureReason

from tests.unit.fakes import make_invocation


def _write_kubeconfig(path: Path, namespace: str) -> None:
    path.write_text(
        f"""
apiVersion: v1
kind: Config
current-context: ctx
contexts:
- name: ctx
  context:
    cluster: c
    namespace: {namespace}
    user: u
clusters:
- name: c
  cluster:
    server: https://example.com
users:
- name: u
  user: {{}}
"""
    )


class TestParserSurface:
    def test_get_fjobs_accepts_single_job_positional(self):
        args = build_parser().parse_args(["get", "fjobs", "myjob"])
        assert args.fjob == "myjob"
        assert args.all is False

    def test_get_fjobs_all_flag(self):
        args = build_parser().parse_args(["get", "fjobs", "--all", "-w"])
        assert args.all is True
        assert args.watch is True

    def test_get_fjobs_watch_defaults_off(self):
        args = build_parser().parse_args(["get", "fjobs"])
        assert args.watch is False
        assert args.all is False

    def test_get_pods_all_flag(self):
        args = build_parser().parse_args(["get", "pods", "--all"])
        assert args.all is True

    def test_get_pods_watch_flag(self):
        args = build_parser().parse_args(["get", "pods", "-w"])
        assert args.watch is True
        assert args.all is False

    def test_fjob_prefix_is_stripped(self):
        assert parse_ref("fjob/myjob") == ("fjob", "myjob")
        assert parse_ref("fjobs/myjob") == ("fjob", "myjob")
        assert parse_ref("fj/myjob") == ("fjob", "myjob")
        assert parse_ref("myjob") == ("fjob", "myjob")

    def test_pod_prefix_is_recognised(self):
        assert parse_ref("pod/my-pod") == ("pod", "my-pod")
        assert parse_ref("pods/my-pod") == ("pod", "my-pod")

    def test_unknown_prefix_is_invalid(self):
        # a slash must never reach a cluster request: the API server reads
        # it as a subresource and answers 403 instead of 404
        assert parse_ref("deploy/myjob") == ("invalid", "deploy/myjob")
        assert parse_ref("fjob/") == ("fjob", "")


class TestFjobNameResolution:
    def test_bare_and_prefixed_names_resolve(self):
        inv = make_invocation()
        assert resolve_fjob_name(inv, "job-a") == "job-a"
        assert resolve_fjob_name(inv, "fjob/job-a") == "job-a"

    def test_pod_ref_is_rejected_outside_logs(self):
        inv = make_invocation()
        result = resolve_fjob_name(inv, "pod/my-pod")
        assert isinstance(result, CommandFailed)
        assert result.reason is FailureReason.INVALID_NAME
        assert "logs" in (result.hint or "")

    def test_unknown_prefix_is_rejected(self):
        inv = make_invocation()
        result = resolve_fjob_name(inv, "deploy/myjob")
        assert isinstance(result, CommandFailed)
        assert result.reason is FailureReason.INVALID_NAME


class TestApiErrorHandling:
    """A rejected (403) or failed cluster request — one line, no traceback."""

    @staticmethod
    def _args():
        return build_parser().parse_args(["get", "fjobs"])

    def test_forbidden_prints_one_line_with_server_message(self, capsys):
        exc = ApiException(
            status=403,
            reason="Forbidden",
            body='{"kind":"Status","status":"Failure","message":"fournosjobs.fournos.dev is forbidden: User \\"u\\" cannot list resource in the namespace \\"ns\\""}',
        )
        code = _api_error(self._args(), exc)
        assert code == 1
        err = capsys.readouterr().err
        assert "error: forbidden" in err
        assert "cannot list resource" in err
        assert "Traceback" not in err

    def test_other_api_error_is_cluster_error(self, capsys):
        exc = ApiException(status=500, reason="Internal Server Error")
        code = _api_error(self._args(), exc)
        assert code == 1
        assert "error: cluster error" in capsys.readouterr().err

    def test_common_flags_accepted_before_subcommand(self):
        args = build_parser().parse_args(
            [
                "--kubeconfig",
                "/tmp/kc",
                "--config",
                "/tmp/cfg",
                "-n",
                "ns",
                "--owner",
                "alice",
                "get",
                "fjobs",
            ]
        )
        assert args.kubeconfig == "/tmp/kc"
        assert args.config == "/tmp/cfg"
        assert args.namespace == "ns"
        assert args.owner == "alice"
        assert args.command == "get"

    def test_common_flags_accepted_after_subcommand(self):
        args = build_parser().parse_args(
            ["get", "fjobs", "--kubeconfig", "/tmp/kc", "-n", "ns"]
        )
        assert args.kubeconfig == "/tmp/kc"
        assert args.namespace == "ns"

    def test_flag_after_subcommand_wins_over_before(self):
        args = build_parser().parse_args(
            [
                "--kubeconfig",
                "/tmp/before",
                "get",
                "fjobs",
                "--kubeconfig",
                "/tmp/after",
            ]
        )
        assert args.kubeconfig == "/tmp/after"

    def test_common_flags_default_when_absent(self):
        args = build_parser().parse_args(["get", "fjobs"])
        assert args.kubeconfig is None
        assert args.namespace is None
        assert args.owner is None
        assert args.config == str(DEFAULT_CONFIG_FILE)


class TestConfigFile:
    def test_default_config_path_is_xdg_fournos(self):
        assert DEFAULT_CONFIG_FILE == (
            Path.home() / ".config" / "fournos" / "fournos-cli.yaml"
        )

    def test_loads_owner_namespace_kubeconfig_keys(self, tmp_path):
        cfg = tmp_path / "fournos-cli.yaml"
        cfg.write_text("owner: alice\nnamespace: bench\nkubeconfig: /tmp/kube\n")
        loaded = _load_config_file(cfg)
        assert loaded == {
            "owner": "alice",
            "namespace": "bench",
            "kubeconfig": "/tmp/kube",
        }

    def test_missing_file_returns_empty(self, tmp_path):
        assert _load_config_file(tmp_path / "nope.yaml") == {}

    def test_non_mapping_file_returns_empty(self, tmp_path):
        cfg = tmp_path / "bad.yaml"
        cfg.write_text("- just\n- a\n- list\n")
        assert _load_config_file(cfg) == {}

    def test_context_namespace_comes_from_resolved_kubeconfig(
        self, tmp_path, monkeypatch
    ):
        """The context namespace must be read from the kubeconfig that will
        actually be used (flag > config file > client default), not from
        $KUBECONFIG when the config file supplies the kubeconfig."""
        file_kc = tmp_path / "file-kubeconfig"
        env_kc = tmp_path / "env-kubeconfig"
        _write_kubeconfig(file_kc, namespace="ns-from-file")
        _write_kubeconfig(env_kc, namespace="ns-from-env")

        cfg = tmp_path / "fournos-cli.yaml"
        cfg.write_text(f"kubeconfig: {file_kc}\n")

        monkeypatch.setenv("KUBECONFIG", str(env_kc))
        monkeypatch.delenv("FOURNOS_WORKLOAD_NAMESPACE", raising=False)
        monkeypatch.delenv("FOURNOS_OWNER", raising=False)

        args = build_parser().parse_args(["get", "fjobs", "--config", str(cfg)])
        invocation = _build_invocation(args)

        assert invocation.resolved_kubeconfig == str(file_kc)
        assert invocation.context_namespace == "ns-from-file"
        assert invocation.resolved_namespace == "ns-from-file"

    def test_context_namespace_comes_from_kubeconfig_flag(self, tmp_path, monkeypatch):
        flag_kc = tmp_path / "flag-kubeconfig"
        env_kc = tmp_path / "env-kubeconfig"
        _write_kubeconfig(flag_kc, namespace="ns-from-flag")
        _write_kubeconfig(env_kc, namespace="ns-from-env")

        monkeypatch.setenv("KUBECONFIG", str(env_kc))
        monkeypatch.delenv("FOURNOS_WORKLOAD_NAMESPACE", raising=False)
        monkeypatch.delenv("FOURNOS_OWNER", raising=False)

        args = build_parser().parse_args(["get", "fjobs", "--kubeconfig", str(flag_kc)])
        invocation = _build_invocation(args)

        assert invocation.resolved_kubeconfig == str(flag_kc)
        assert invocation.context_namespace == "ns-from-flag"
