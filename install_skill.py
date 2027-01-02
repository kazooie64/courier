"""Install the Courier skill once per local user, without registering chats."""
import argparse
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parent
HOSTS = {"codex": ".agents", "claude": ".claude"}
RUNTIME = ("courier.py", "text_attachment.py", "verified_copy.py", "local_routes.py", "async_delivery.py", "dispatch_attempt.py", "chat_selection.py", "title_selection.py", "code_order.py")


INBOX = ("active_inbox.py", "push_identity.py", "push_hooks.py", "idle_wake.py")


def package(root):
    skill = root / "skills" / "courier"
    files = {Path(name): (skill / name).read_bytes()
             for name in ("SKILL.md", "agents/openai.yaml")}
    for name in (*RUNTIME, *INBOX):
        files[Path("scripts") / name] = (root / name).read_bytes()
    return files


def install(home, hosts, files, check=False):
    pending = []
    for host in hosts:
        target = home / HOSTS[host] / "skills" / "courier"
        if target.is_symlink() or target.is_junction():
            raise ValueError(f"Refusing to replace linked skill at {target}")
        if target.exists():
            if not target.is_dir() or any(
                not (target / key).is_file() or (target / key).read_bytes() != value
                for key, value in files.items()
            ):
                raise ValueError(f"Existing skill differs at {target}. Preserve it before reinstalling.")
            print(f"Verified {host} at {target}")
        elif check:
            raise ValueError(f"Missing {host} skill at {target}")
        else:
            pending.append((host, target))
    for host, target in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            folder = Path(stage) / "courier"
            for key, value in files.items():
                path = folder / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            folder.rename(target)
        print(f"Installed {host} at {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=(*HOSTS, "both"), default="both")
    parser.add_argument("--check", action="store_true", help="Verify installed files without changes")
    args = parser.parse_args()
    try:
        hosts = list(HOSTS) if args.host == "both" else [args.host]
        install(Path.home(), hosts, package(ROOT), args.check)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Courier setup stopped. {error}\n")


if __name__ == "__main__":
    main()
