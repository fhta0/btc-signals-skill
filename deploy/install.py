"""Offline installation from a private, staged local wheelhouse."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import zipfile
from email.parser import BytesParser

ROOT=Path(__file__).resolve().parents[1]
MAX_WHEEL=100_000_000
MAX_WHEELS=128
MAX_TOTAL=1_000_000_000
SAFE_WHEEL=re.compile(r"[A-Za-z0-9._-]+\.whl\Z")


def _plain(path,directory=True,private=False):
    st=path.lstat()
    if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)) or getattr(st,"st_file_attributes",0)&0x400:
        raise ValueError("unsafe path")
    if not directory and st.st_nlink!=1: raise ValueError("unsafe hard link")
    if private and os.name=="posix" and (st.st_uid!=os.getuid() or st.st_mode&(0o077 if directory else 0o022)):
        raise ValueError("private owner required")
    return st


def _windows_drive(path):
    if (len(path.drive)!=2 or path.drive[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            or path.drive[1]!=":" or path.root!="\\" or any(":" in p or p.endswith((" ",".")) or Path(p).is_reserved() for p in path.parts[1:])):
        raise ValueError("local path required")
    import ctypes
    get=ctypes.windll.kernel32.GetDriveTypeW
    get.argtypes=[ctypes.c_wchar_p];get.restype=ctypes.c_uint
    if get(path.anchor)!=3: raise ValueError("fixed drive required")


def _local_directory(value,private=False):
    path=Path(value)
    if not path.is_absolute() or ".." in path.parts: raise ValueError("absolute path required")
    if os.name=="nt": _windows_drive(path)
    for item in (path,*path.parents): _plain(item)
    resolved=path.resolve(strict=True)
    if os.name=="nt": _windows_drive(resolved)
    for item in (resolved,*resolved.parents): _plain(item)
    if private:
        if resolved.is_relative_to(ROOT) or ROOT.is_relative_to(resolved): raise ValueError("external directory required")
        for item in (resolved,*resolved.parents):
            try: (item/".git").lstat()
            except FileNotFoundError: continue
            raise ValueError("external directory required")
        _plain(resolved,private=True)
    return resolved


def _wheel_info(path):
    if not SAFE_WHEEL.fullmatch(path.name): raise ValueError("invalid wheel name")
    if os.name=="nt": _windows_drive(path)
    st=_plain(path,False,True)
    if not 0<st.st_size<=MAX_WHEEL: raise ValueError("wheel size")
    return st


def _inventory(house):
    rows=[]
    for path in house.iterdir():
        # Explicit wheelhouse, no HTML/index files, subdirectories, links or
        # silently ignored alternative dependency sources.
        rows.append((path,_wheel_info(path)))
        if len(rows)>MAX_WHEELS: raise ValueError("wheelhouse capacity")
    if not rows or sum(x.st_size for _,x in rows)>MAX_TOTAL: raise ValueError("wheelhouse capacity")
    return rows


def _same(before,after):
    return (os.path.samestat(before,after) and before.st_size==after.st_size
            and before.st_mtime_ns==after.st_mtime_ns and before.st_ctime_ns==after.st_ctime_ns
            and after.st_nlink==1)


def _same_open(before,after):
    # Windows path stat and handle fstat may report different subsecond
    # timestamp resolution. Recheck path timestamps separately below; bind
    # the open descriptor by file identity and length on both platforms.
    if os.name=="posix": return _same(before,after)
    return os.path.samestat(before,after) and before.st_size==after.st_size


def _copy_checked(path,info,destination=None):
    h=hashlib.sha256();size=0
    with path.open("rb") as stream:
        if not _same_open(info,os.fstat(stream.fileno())): raise ValueError("wheel changed")
        out=None
        try:
            if destination:
                fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
                out=os.fdopen(fd,"wb")
            while block:=stream.read(1024*1024):
                size+=len(block)
                if size>info.st_size: raise ValueError("wheel changed")
                h.update(block)
                if out: out.write(block)
            if out: out.flush();os.fsync(out.fileno())
            if size!=info.st_size or not _same_open(info,os.fstat(stream.fileno())) or not _same(info,_wheel_info(path)):
                raise ValueError("wheel changed")
        finally:
            if out: out.close()
    return h.hexdigest()


def _no_direct_dependencies(path):
    # Only local wheels may participate, including transitive dependencies.
    # Refuse direct-reference metadata and malformed/oversized METADATA.
    try:
        with zipfile.ZipFile(path) as archive:
            metadata=[x for x in archive.infolist() if x.filename.endswith(".dist-info/METADATA")]
            if len(metadata)!=1 or metadata[0].file_size>1_000_000: raise ValueError("wheel metadata")
            msg=BytesParser().parsebytes(archive.read(metadata[0]))
            if not msg.get("Name") or not msg.get("Version") or any("@" in x for x in msg.get_all("Requires-Dist",[])):
                raise ValueError("wheel metadata")
    except (zipfile.BadZipFile,RuntimeError): raise ValueError("wheel metadata") from None


def preflight(root,wheel,wheelhouse,sha256,*,windows_acl_acknowledged=False):
    if sys.version_info[:2]!=(3,12): raise ValueError("Python 3.12 required")
    if os.name=="nt" and windows_acl_acknowledged is not True: raise ValueError("Windows ACL acknowledgement required")
    if type(sha256) is not str or not re.fullmatch(r"[0-9a-fA-F]{64}",sha256): raise ValueError("SHA-256 required")
    root=_local_directory(root,private=True);wheelhouse=_local_directory(wheelhouse,private=True)
    if root.is_relative_to(wheelhouse) or wheelhouse.is_relative_to(root): raise ValueError("separate directories required")
    wheel=Path(wheel)
    if not wheel.is_absolute() or ".." in wheel.parts or _local_directory(wheel.parent)!=wheelhouse: raise ValueError("wheel must be in wheelhouse")
    if not wheel.name.startswith("crypto_investment_advisor-"): raise ValueError("reviewed wheel required")
    wheel=wheelhouse/wheel.name
    _inventory(wheelhouse)
    if _copy_checked(wheel,_wheel_info(wheel))!=sha256.lower(): raise ValueError("wheel digest mismatch")
    try: (root/"runtime").lstat()
    except FileNotFoundError: pass
    else: raise ValueError("runtime exists")
    return root,wheel,wheelhouse


_AUDIT=r"""
import importlib.metadata as m, json, pathlib, sys, sysconfig, urllib.parse, urllib.request
target=pathlib.Path(sys.prefix).resolve()
stage=pathlib.Path(sys.argv[1]).resolve()
if pathlib.Path(sys.argv[2]).resolve().parent!=stage: raise SystemExit(2)
expected=pathlib.Path(sys.argv[2]).resolve()
if pathlib.Path(sys.argv[3]).resolve()!=target: raise SystemExit(2)
sites={pathlib.Path(sysconfig.get_path(k)).resolve() for k in ("purelib","platlib")}
if not all(p.is_relative_to(target) for p in sites): raise SystemExit(2)
found=0
for dist in m.distributions():
    location=pathlib.Path(dist.locate_file("")).resolve()
    if location not in sites: raise SystemExit(2)
    raw=dist.read_text("direct_url.json")
    if raw is not None:
        data=json.loads(raw)
        url=urllib.parse.urlsplit(data.get("url",""))
        if url.scheme!="file" or url.netloc or url.query or url.fragment: raise SystemExit(2)
        if pathlib.Path(urllib.request.url2pathname(url.path)).resolve()!=expected: raise SystemExit(2)
        if dist.metadata["Name"].lower().replace("_","-")!="crypto-investment-advisor": raise SystemExit(2)
        found+=1
if found!=1: raise SystemExit(2)
"""


def install(root,wheel,wheelhouse,sha256,*,apply=False,windows_acl_acknowledged=False):
    root,wheel,wheelhouse=preflight(root,wheel,wheelhouse,sha256,windows_acl_acknowledged=windows_acl_acknowledged)
    if not apply: return "preflight_ok"
    keep={"PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","TEMP","TMP","TMPDIR","HOME","USERPROFILE","LOCALAPPDATA","APPDATA"}
    env={k:v for k,v in os.environ.items() if k.upper() in keep}
    # Python -I isolates Python imports. PIP_CONFIG_FILE=null intentionally
    # without pip --isolated: disable ALL pip config files, retain this env.
    env["PYTHONUTF8"]="1";env["PIP_CONFIG_FILE"]=os.devnull
    target=root/"runtime"
    target.mkdir(mode=0o700)
    stage=target/"wheelhouse"
    stage.mkdir(mode=0o700)
    house_id=_plain(wheelhouse,private=True)
    rows=_inventory(wheelhouse)
    verified={}
    for path,info in rows:
        dest=stage/path.name
        verified[path.name]=_copy_checked(path,info,dest)
        _no_direct_dependencies(dest)
    if (not os.path.samestat(house_id,_plain(wheelhouse,private=True))
            or verified.get(wheel.name)!=sha256.lower()): raise ValueError("wheel changed")
    local=stage/wheel.name
    def run(args):
        subprocess.run([str(x) for x in args],cwd=root,env=env,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    run([sys.executable,"-I","-m","venv",target])
    python=target/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    # Revalidate staged inventory after interpreter creation. Original source
    # paths never enter pip; private staging is protected by owner/ACL boundary.
    if {p.name:_copy_checked(p,st) for p,st in _inventory(stage)}!=verified: raise ValueError("stage changed")
    run([python,"-I","-m","pip","--disable-pip-version-check","install","--no-index","--only-binary=:all:","--find-links",stage,local])
    run([python,"-I","-c",_AUDIT,stage,local,target])
    run([python,"-I","-m","crypto_advisor","--demo"])
    return "installed_offline"


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",required=True);p.add_argument("--wheel",required=True)
    p.add_argument("--wheelhouse",required=True);p.add_argument("--sha256",required=True)
    p.add_argument("--apply",action="store_true")
    p.add_argument("--windows-acl-acknowledged",action="store_true")
    args=p.parse_args(argv)
    try: status=install(args.root,args.wheel,args.wheelhouse,args.sha256,apply=args.apply,windows_acl_acknowledged=args.windows_acl_acknowledged)
    except (ValueError,OSError,subprocess.SubprocessError): print("installation_blocked");return 2
    print(status);return 0


if __name__=="__main__": raise SystemExit(main())
