"""Offline, local-wheel installation into one fresh, explicitly selected venv."""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]


def _plain(path,directory=True):
    st=path.lstat()
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)) or getattr(st,"st_file_attributes",0)&0x400:
        raise ValueError("unsafe path")
    return st


def _local_directory(value,private=False):
    path=Path(value)
    if not path.is_absolute() or ".." in path.parts: raise ValueError("absolute path required")
    if os.name=="nt":
        if len(path.drive)!=2 or path.root!="\\" or any(":" in p or p.endswith((" ",".")) or Path(p).is_reserved() for p in path.parts[1:]):
            raise ValueError("local path required")
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor)!=3: raise ValueError("fixed drive required")
    for item in (path,*path.parents): _plain(item)
    resolved=path.resolve(strict=True)
    for item in (resolved,*resolved.parents): _plain(item)
    if private:
        if resolved.is_relative_to(ROOT) or ROOT.is_relative_to(resolved): raise ValueError("external runtime directory required")
        for item in (resolved,*resolved.parents):
            try: (item/".git").lstat()
            except FileNotFoundError: continue
            raise ValueError("external runtime directory required")
        st=_plain(resolved)
        if os.name=="posix" and (st.st_uid!=os.getuid() or st.st_mode&0o077): raise ValueError("private owner-only directory required")
    return resolved


def preflight(root,wheel,wheelhouse,sha256):
    if sys.version_info[:2]!=(3,12): raise ValueError("Python 3.12 required")
    root=_local_directory(root,private=True);wheelhouse=_local_directory(wheelhouse)
    wheel=Path(wheel)
    if not wheel.is_absolute() or ".." in wheel.parts or wheel.parent.resolve(strict=True)!=wheelhouse: raise ValueError("wheel must be in wheelhouse")
    _local_directory(wheel.parent);st=_plain(wheel,False)
    if not 0<st.st_size<=100_000_000 or not wheel.name.startswith("crypto_investment_advisor-") or wheel.suffix!=".whl": raise ValueError("reviewed wheel required")
    with wheel.open("rb") as stream:
        if not os.path.samestat(st,os.fstat(stream.fileno())): raise ValueError("wheel changed")
        if hashlib.file_digest(stream,"sha256").hexdigest()!=sha256: raise ValueError("wheel digest mismatch")
    try: (root/"runtime").lstat()
    except FileNotFoundError: pass
    else: raise ValueError("runtime exists")
    return root,wheel,wheelhouse


def install(root,wheel,wheelhouse,sha256,*,apply=False):
    root,wheel,wheelhouse=preflight(root,wheel,wheelhouse,sha256)
    if not apply: return "preflight_ok"
    # Trusted local wheelhouse only. Do not forward exchange/model/email
    # credentials, pip overrides or Python import injection into children.
    keep={"PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","TEMP","TMP","TMPDIR","HOME","USERPROFILE","LOCALAPPDATA","APPDATA"}
    env={k:v for k,v in os.environ.items() if k.upper() in keep}
    env["PYTHONUTF8"]="1";env["PIP_CONFIG_FILE"]=os.devnull
    target=root/"runtime"
    # Reserve fresh directory, preventing venv from adopting an existing tree.
    target.mkdir(mode=0o700)
    def run(args):
        subprocess.run([str(x) for x in args],cwd=root,env=env,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    run([sys.executable,"-I","-m","venv",target])
    python=target/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    run([python,"-I","-m","pip","--isolated","--disable-pip-version-check","install","--no-index","--only-binary=:all:","--find-links",wheelhouse,wheel])
    run([python,"-I","-m","crypto_advisor","--demo"])
    return "installed_offline"


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",required=True);p.add_argument("--wheel",required=True)
    p.add_argument("--wheelhouse",required=True);p.add_argument("--sha256",required=True)
    p.add_argument("--apply",action="store_true")
    args=p.parse_args(argv)
    try: status=install(args.root,args.wheel,args.wheelhouse,args.sha256,apply=args.apply)
    except (ValueError,OSError,subprocess.SubprocessError): print("installation_blocked");return 2
    print(status);return 0


if __name__=="__main__": raise SystemExit(main())
