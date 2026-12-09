"""Fail if the audio sidecar depends on network-capable crates or WinSock."""

import argparse
from pathlib import Path
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CRATE = ROOT / "audio_sidecar"

# The sidecar never talks to the network; crates that can are rejected by name.
FORBIDDEN_CRATES = {
    "reqwest", "hyper", "hyper-util", "hyper-tls", "hyper-rustls", "h2", "http-body",
    "ureq", "curl", "curl-sys", "isahc", "surf", "attohttpc", "minreq", "tiny_http",
    "rouille", "actix-web", "axum", "warp", "tungstenite", "tokio-tungstenite",
    "native-tls", "rustls", "rustls-native-certs", "webpki-roots", "openssl", "openssl-sys",
    "quinn", "socket2", "mio", "tokio", "async-std", "smol", "trust-dns-resolver",
    "hickory-resolver", "hickory-proto", "libp2p", "zeromq", "nng",
}
FORBIDDEN_FEATURE_PREFIXES = ("Win32_Networking",)
DEPENDENCY_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


def _dependency_tables(manifest):
    for table in DEPENDENCY_TABLES:
        yield table, manifest.get(table, {})
    for target, body in manifest.get("target", {}).items():
        for table in DEPENDENCY_TABLES:
            yield f"target.{target}.{table}", body.get(table, {})
    yield "workspace.dependencies", manifest.get("workspace", {}).get("dependencies", {})


def check(crate_dir=DEFAULT_CRATE):
    crate_dir = Path(crate_dir)
    problems = []
    lock_path = crate_dir / "Cargo.lock"
    manifest_path = crate_dir / "Cargo.toml"
    if not lock_path.is_file():
        problems.append("Cargo.lock is missing")
    else:
        lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
        for package in lock.get("package", []):
            if package.get("name") in FORBIDDEN_CRATES:
                problems.append(f"forbidden network crate in Cargo.lock: {package['name']}")
    if not manifest_path.is_file():
        problems.append("Cargo.toml is missing")
    else:
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        for table, dependencies in _dependency_tables(manifest):
            for name, spec in dependencies.items():
                if name in FORBIDDEN_CRATES:
                    problems.append(f"forbidden network crate in Cargo.toml [{table}]: {name}")
                features = spec.get("features", []) if isinstance(spec, dict) else []
                for feature in features:
                    if feature.startswith(FORBIDDEN_FEATURE_PREFIXES):
                        problems.append(f"forbidden feature {feature} of {name} in Cargo.toml [{table}]")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(DEFAULT_CRATE), help="crate directory")
    args = parser.parse_args(argv)
    problems = check(args.root)
    for problem in problems:
        print(problem)
    print(f"Sidecar dependencies: {'FAILED' if problems else 'OK'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
