#!/usr/bin/env python3
"""ccbundle - move git repos in and out of a Claude chat sandbox with git bundles.

Your machine:
  ccbundle.py export REPO [REPO ...]       full bundles, one .tar to upload
  ccbundle.py export --incremental REPO    only commits since the last export
  ccbundle.py import FILE [--repo PATH]    fetch claude/* branches from a
                                           bundle (or .tar) Claude sent back

Sandbox (Claude):
  ccbundle.py unpack FILE [--dest DIR]     clone every bundle in FILE
  ccbundle.py return REPO [--base REF]     bundle claude/* branches to send back

Notes:
  - A new chat starts with an empty sandbox, so the first upload in each chat
    must be a full export. --incremental is for later uploads in the same chat.
  - import never touches your own branches: it only creates or updates local
    branches named claude/*, which you review and merge yourself.
  - The last export per branch is recorded under refs/ccbundle/<branch>.
"""
import argparse
import datetime
import os
import subprocess
import sys
import tarfile
import tempfile

SYNC_NS = "refs/ccbundle/"
CLAUDE_NS = "refs/heads/claude/"


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit("git %s failed in %s:\n%s" % (" ".join(args), repo, r.stderr.strip()))
    return r.stdout.strip()


def stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def repo_name(repo):
    top = git(repo, "rev-parse", "--show-toplevel")
    return os.path.basename(top)


def heads(repo):
    out = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/")
    return dict(reversed(line.split(" ", 1)) for line in out.splitlines() if line)


def export_one(repo, outdir, incremental):
    name = repo_name(repo)
    path = os.path.join(outdir, "%s_%s.bundle" % (name, stamp()))
    args = ["bundle", "create", path, "--branches", "--tags"]
    if incremental:
        prev = git(repo, "for-each-ref", "--format=%(objectname)", SYNC_NS)
        if not prev:
            sys.exit("%s: no previous export recorded, run a full export first" % name)
        args += ["--not"] + prev.splitlines()
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if r.returncode != 0:
        if "empty bundle" in r.stderr:
            print("%s: nothing new since last export, skipped" % name)
            return None
        sys.exit("bundle failed for %s:\n%s" % (name, r.stderr.strip()))
    for sha, ref in heads(repo).items():
        git(repo, "update-ref", SYNC_NS + ref[len("refs/heads/"):], sha)
    kind = "incremental" if incremental else "full"
    print("%s: %s bundle %s (%d KB)" % (name, kind, os.path.basename(path),
                                         os.path.getsize(path) // 1024))
    return path


def cmd_export(a):
    os.makedirs(a.out, exist_ok=True)
    bundles = [b for b in (export_one(r, a.out, a.incremental) for r in a.repos) if b]
    if not bundles:
        return
    if len(bundles) == 1 and not a.tar:
        print("upload: %s" % bundles[0])
        return
    tar_path = os.path.join(a.out, "ccbundle_%s.tar" % stamp())
    with tarfile.open(tar_path, "w") as t:
        for b in bundles:
            t.add(b, arcname=os.path.basename(b))
    for b in bundles:
        os.remove(b)
    print("upload: %s (%d KB)" % (tar_path, os.path.getsize(tar_path) // 1024))


def expand(path, workdir):
    """Return a list of bundle paths from a .bundle or a .tar of bundles."""
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as t:
            members = [m for m in t.getmembers()
                       if m.isfile() and m.name.endswith(".bundle") and "/" not in m.name]
            if hasattr(tarfile, "data_filter"):
                t.extractall(workdir, members=members, filter="data")
            else:
                t.extractall(workdir, members=members)
        return [os.path.join(workdir, m.name) for m in members]
    return [path]


def bundle_name(bundle):
    base = os.path.basename(bundle)[: -len(".bundle")]
    return base.rsplit("_", 1)[0] if "_" in base else base


def cmd_unpack(a):
    os.makedirs(a.dest, exist_ok=True)
    work = tempfile.mkdtemp(prefix="ccbundle_")
    for b in expand(a.file, work):
        name = bundle_name(b)
        dest = os.path.join(a.dest, name)
        if os.path.isdir(os.path.join(dest, ".git")):
            git(dest, "bundle", "verify", os.path.abspath(b))
            git(dest, "fetch", "--update-head-ok", os.path.abspath(b),
                "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
            print("%s: updated %s" % (name, dest))
        else:
            r = subprocess.run(["git", "clone", "-q", b, dest], capture_output=True, text=True)
            if r.returncode != 0:
                sys.exit("clone failed for %s:\n%s" % (name, r.stderr.strip()))
            # create local branches for every branch in the bundle
            remote = git(dest, "for-each-ref", "--format=%(refname:strip=3)",
                         "refs/remotes/origin/")
            for br in remote.splitlines():
                if br != "HEAD":
                    git(dest, "branch", "-f", br, "origin/" + br, check=False)
            print("%s: cloned to %s" % (name, dest))


def cmd_return(a):
    repo = a.repo
    name = repo_name(repo)
    refs = git(repo, "for-each-ref", "--format=%(refname)", CLAUDE_NS).splitlines()
    if not refs:
        sys.exit("%s: no claude/* branches to return" % name)
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, "%s_claude_%s.bundle" % (name, stamp()))
    args = ["bundle", "create", path] + refs
    if a.base:
        args += ["--not", a.base]
    git(repo, *args)
    print("return: %s (%d KB) with %s" % (path, os.path.getsize(path) // 1024,
                                          ", ".join(r[len("refs/heads/"):] for r in refs)))


def cmd_import(a):
    repo = a.repo
    work = tempfile.mkdtemp(prefix="ccbundle_")
    mine = repo_name(repo)
    for b in expand(a.file, work):
        if not bundle_name(b).startswith(mine):
            print("skip %s (not for %s)" % (os.path.basename(b), mine))
            continue
        git(repo, "bundle", "verify", os.path.abspath(b))
        out = git(repo, "fetch", os.path.abspath(b),
                  "+refs/heads/claude/*:refs/heads/claude/*")
        print(out or "fetched claude/* from %s" % os.path.basename(b))
        for br in git(repo, "for-each-ref", "--format=%(refname:short)",
                      CLAUDE_NS).splitlines():
            print("  review: git log --oneline main..%s   merge: git merge %s" % (br, br))


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="bundle repos to upload to a chat")
    e.add_argument("repos", nargs="+")
    e.add_argument("--incremental", action="store_true")
    e.add_argument("--tar", action="store_true", help="always wrap in a .tar")
    e.add_argument("--out", default=os.path.expanduser("/mnt/c/Users/USUARIO/Downloads/ccbundle_out"))
    e.set_defaults(func=cmd_export)

    i = sub.add_parser("import", help="fetch claude/* branches Claude sent back")
    i.add_argument("file")
    i.add_argument("--repo", default=".")
    i.set_defaults(func=cmd_import)

    u = sub.add_parser("unpack", help="(sandbox) clone bundles from an upload")
    u.add_argument("file")
    u.add_argument("--dest", default="repos")
    u.set_defaults(func=cmd_unpack)

    r = sub.add_parser("return", help="(sandbox) bundle claude/* branches")
    r.add_argument("repo")
    r.add_argument("--base", help="ref the user already has, e.g. origin/main")
    r.add_argument("--out", default="outbox")
    r.set_defaults(func=cmd_return)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
