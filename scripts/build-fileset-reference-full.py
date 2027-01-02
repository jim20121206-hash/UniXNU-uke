#!/usr/bin/env python3
"""Build a symbol-bearing RELEASE/LTO comparison kernel with the native build inputs.

The prelink matcher names Apple's original functions by matching them against this
symbol-bearing build of the same patched XNU source.  The build must therefore use
the exact feature flags and the exact archives of the native kernel: a reference
built with only a fixed subset of archives or with generic defines leaves the
device archives' functions unmatched, and the prelink regression policy treats
those as new stubs.

The native build script computes those inputs from the board configuration.  To
avoid duplicating its logic, this builder asks that script for the exact make
argv by putting a recording ``make`` first on PATH.  The recorder stores the
kernel make invocation and stops the capture run before it links.  The captured
argv is then rewritten only in the ways required for a comparison build:
KERNEL_CONFIGS=RELEASE, BUILD_LTO=1 and private source/OBJROOT/SYMROOT/DSTROOT
paths.  Everything else (feature defines, per-object flags, archives, chained
fixups, versions and deployment) stays identical to the native build.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def tree_hash(path):
    """Hash inputs by content; follow SDK header-directory links as the compiler does."""
    if not path.is_dir():
        raise FileNotFoundError(path)
    digest = hashlib.sha256()
    for directory, dirs, files in os.walk(path, followlinks=True):
        dirs[:] = sorted(d for d in dirs if d != '.git')
        for name in sorted(files):
            item = Path(directory) / name
            digest.update(str(item.relative_to(path)).encode() + b'\0')
            digest.update(file_hash(item).encode() + b'\0')
    return digest.hexdigest()


def reusable(final, record, inputs):
    try:
        saved = json.loads(record.read_text())
        return saved['inputs'] == inputs and saved['sha256'] == file_hash(final)
    except (OSError, ValueError, KeyError):
        return False


def linked_objects(directory, lto):
    if lto:
        # XNU splits the final link into non-LTO objects and the code generated
        # by its intermediate LTO link. There is no link.filelist in this mode.
        objects = (directory / 'nonltolink.filelist').read_text().splitlines()
        generated = directory / 'justlto.o'
        objects += [str(p) for p in sorted(generated.glob('*.o'))] if generated.is_dir() else [str(generated)]
    else:
        objects = (directory / 'link.filelist').read_text().splitlines()
        objects += [str(directory / name) for name in
                    ('version.o', 'lastkerneldataconst.o', 'lastkernelconstructor.o')
                    if (directory / name).is_file()]
    return [str(Path(name) if Path(name).is_absolute() else directory / name)
            for name in objects if name.strip()]


def archive_inputs(args, sdk):
    """Every archive/object the captured native link consumes, for the export check."""
    result = []
    for argument in args:
        if not argument.startswith(('LD_KERNEL_ARCHIVES=', 'XNU_EXTERNAL_KERNEL_ARCHIVES=')):
            continue
        for token in shlex.split(argument.split('=', 1)[1]):
            if token.startswith('-Wl,-force_load,'):
                token = token[len('-Wl,-force_load,'):]
            if token.startswith('-l'):
                candidate = sdk / 'usr/local/lib/kernel' / f'lib{token[2:]}.a'
                if candidate.is_file():
                    result.append(str(candidate))
            elif token.endswith(('.a', '.o')) and Path(token).is_file():
                result.append(token)
    unique = []
    for path in result:
        if path not in unique:
            unique.append(path)
    return unique


def require_link_phase(directory, lto, returncode, build_log, log_path):
    """Only repair comparison-link exports after compilation reached the link."""
    errors = re.findall(r'^.*:\d+:\d+: (?:fatal )?error:.*$', build_log, re.M)
    filelist = directory / ('nonltolink.filelist' if lto else 'link.filelist')
    if errors or not filelist.is_file():
        detail = '\n'.join(errors[:5]) or f'Link input list was not generated: {filelist}'
        raise SystemExit(f'RELEASE reference compilation failed ({returncode}); log {log_path}\n{detail}')


def target_define(target):
    if target not in ('ios', 'macosx'):
        raise SystemExit('UNIXNU_XNU_TARGET must be ios or macosx')
    return '-DXNU_TARGET_OS_OSX' if target == 'macosx' else '-DXNU_TARGET_OS_IOS'


def capture_native_make(root, env):
    """Return the exact make argv computed by the board's native XNU build script."""
    script = root / 'scripts/build-xnu-4k-baseline.sh'
    if not script.is_file():
        raise SystemExit(f'native kernel build script missing: {script}')
    staging = root / 'build/xnu/fileset-reference'
    staging.mkdir(parents=True, exist_ok=True)
    record = staging / 'native-make-argv.json'
    record.unlink(missing_ok=True)
    real_make = shutil.which('make', path=env.get('PATH'))
    if not real_make:
        raise SystemExit('make not found on PATH while capturing the native build inputs')
    wrapper_dir = staging / 'capture-bin'
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    wrapper = wrapper_dir / 'make'
    wrapper.write_text(
        '#!/bin/bash\n'
        'for argument in "$@"; do\n'
        '  case "$argument" in\n'
        '    CFLAGS_EXTRA=*)\n'
        '      case " $* " in\n'
        '        *" KERNEL_CONFIGS=DEVELOPMENT "*)\n'
        "          python3 -c 'import json,os,sys; json.dump({\"make\": sys.argv[1], \"args\": sys.argv[2:]}, open(os.environ[\"XNU_NATIVE_MAKE_RECORD\"], \"w\"))' "
        + shlex.quote(real_make) + ' "$@"\n'
        '          exit 1\n'
        '          ;;\n'
        '      esac\n'
        '      ;;\n'
        '  esac\n'
        'done\n'
        'exec ' + shlex.quote(real_make) + ' "$@"\n'
    )
    wrapper.chmod(0o755)
    capture_env = dict(env)
    capture_env['PATH'] = str(wrapper_dir) + os.pathsep + env.get('PATH', '')
    capture_env['XNU_NATIVE_MAKE_RECORD'] = str(record)
    result = subprocess.run(['bash', str(script)], cwd=root, env=capture_env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    (staging / 'native-make-capture.log').write_bytes(result.stdout)
    if not record.is_file():
        sys.stderr.write((result.stdout or b'').decode('utf-8', 'replace')[-6000:])
        raise SystemExit(f'native build script did not reach its kernel make invocation; log {staging / "native-make-capture.log"}')
    captured = json.loads(record.read_text())
    return [captured['make'], *captured['args']]


OWNER_INSTRUMENT = re.compile(r'-DXNU_OWNER_[A-Za-z0-9_]+(?:=[^\s]*)?')


def without_owner_instruments(args):
    """Drop the port's development-only owner instruments from the comparison build.

    The native kernel is DEVELOPMENT and keeps them.  Their patches explicitly
    refuse a RELEASE or DEBUG build with #error, and the code they add is not
    part of Apple's kernel, so the symbol-bearing comparison build excludes
    them while every other native feature flag stays identical.
    """
    cleaned = []
    for argument in args:
        if '_CFLAGS_ADD=' in argument or '_SFLAGS_ADD=' in argument:
            name, value = argument.split('=', 1)
            value = OWNER_INSTRUMENT.sub('', value)
            value = re.sub(r'\s*-include\s+\S*owner-data-volume\.h', '', value)
            value = re.sub(r'[ \t]{2,}', ' ', value).strip()
            argument = name + '=' + value
        elif argument.startswith('CFLAGS_EXTRA='):
            value = OWNER_INSTRUMENT.sub('', argument.split('=', 1)[1])
            argument = 'CFLAGS_EXTRA=' + re.sub(r'[ \t]{2,}', ' ', value).strip()
        cleaned.append(argument)
    return cleaned


def reference_arguments(native_argv, source, output, mode, ios):
    args = list(native_argv)
    seen = set()
    for index, value in enumerate(args):
        if value == 'KERNEL_CONFIGS=DEVELOPMENT':
            args[index] = 'KERNEL_CONFIGS=RELEASE'
            seen.add('config')
        elif value == 'BUILD_LTO=0':
            args[index] = 'BUILD_LTO=' + ('1' if mode == 'lto' else '0')
            seen.add('lto')
        elif value.startswith('OBJROOT='):
            args[index] = f'OBJROOT={output}/{mode}-obj'
            seen.add('objroot')
        elif value.startswith('SYMROOT='):
            args[index] = f'SYMROOT={output}/{mode}-sym'
            seen.add('symroot')
        elif value.startswith('DSTROOT='):
            args[index] = f'DSTROOT={output}/{mode}-dst'
            seen.add('dstroot')
    for index, value in enumerate(args):
        if value == '-C' and index + 1 < len(args) and Path(args[index + 1]).name == 'xnu-work':
            args[index + 1] = str(source)
            seen.add('source')
    missing = {'config', 'lto', 'objroot', 'symroot', 'dstroot', 'source'} - seen
    if missing:
        raise SystemExit(f'native make arguments lack expected fields: {sorted(missing)}')
    args = without_owner_instruments(args)
    if mode == 'lto':
        args.append(f'LDFLAGS_KERNEL_LTO=-miphoneos-version-min={ios} -Wl,-mllvm,-inline-threshold=100')
    return args


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path, help='prepared XNU build tree of the OS profile')
    parser.add_argument('--lto', action='store_true', help='enable the RELEASE default link-time optimization')
    options = parser.parse_args()
    mode = 'lto' if options.lto else 'snapshot'
    root = options.tree.resolve()
    # Prepare XNU's existing Linux adaptations before copying the reference.
    prepare = root / 'scripts/linux/prepare-xnu.py'
    if os.uname().sysname == 'Linux' and prepare.is_file():
        subprocess.run(['python3', str(prepare), 'source'], cwd=root, check=True)
    build_root = root / 'build/xnu/fileset-reference'
    final = build_root / 'mach.release.bcm2837.unstripped.noctf'
    cache_record = final.with_suffix('.json')
    if os.environ.get('UNIXNU_PINNED_REFERENCE') == '1':
        # Packaging on Linux consumes an Apple-clang comparison kernel built
        # separately on macOS. Its compiler matches Apple's; the Linux clang
        # produces a worse pairing even when the inputs are identical.
        if not final.is_file():
            raise SystemExit(f'pinned Apple-clang fileset reference missing: {final}')
        print('using pinned Apple-clang fileset reference', final, file_hash(final), flush=True)
        return
    sdk = root / '.cache/fakeroot'
    target = os.environ.get('UNIXNU_XNU_TARGET', 'ios')
    deployment = target_define(target)
    ios = os.environ.get('UNIXNU_IOS_VERSION', '27.0')
    env = dict(os.environ, KERNEL_SDKROOT=str(sdk),
               XNU_AVAILABILITY_PL=str(sdk / 'usr/local/libexec/availability.pl'))
    if os.uname().sysname == 'Linux':
        clt = os.environ.get('CLT_PREFIX', '/opt/unixnu-linux/CommandLineTools/usr')
        env.update(PLATFORM='iPhoneOS', HOST_CC=f'{clt}/bin/xnu-host-cc', MIGCOM=f'{clt}/libexec/migcom')
    # Capture first: the native build script may rewrite the shared tree while
    # computing its inputs, and the private copy must match what it leaves.
    native_argv = capture_native_make(root, env)
    if not any(a.startswith('KERNEL_CONFIGS=DEVELOPMENT') for a in native_argv):
        raise SystemExit('captured make argv is not the native DEVELOPMENT kernel build')
    if not any(a.startswith('CFLAGS_EXTRA=') for a in native_argv):
        raise SystemExit('captured make argv lacks CFLAGS_EXTRA')
    if not any(a.startswith('LD_KERNEL_ARCHIVES=') for a in native_argv):
        raise SystemExit('captured make argv lacks LD_KERNEL_ARCHIVES')
    print('captured native make arguments:', len(native_argv), 'operands', flush=True)
    inputs = {
        'mode': mode,
        'target': target,
        'full_native_inputs': True,
        'script': file_hash(Path(__file__)),
        'source': tree_hash(root / '.cache/xnu-work'),
        'sdk': tree_hash(sdk),
        'native_make_argv': native_argv,
        'versions': {name: os.environ.get(name, default) for name, default in (
            ('UNIXNU_IOS_VERSION', '26.0'), ('UNIXNU_XNU_DARWIN', '25.5.0'),
            ('UNIXNU_XNU_VERSION', '12377.121.6'))},
        'compiler': subprocess.check_output(['xcrun', 'clang', '--version'], text=True),
        'environment': {name: value for name, value in os.environ.items()
                        if name.startswith(('XNU_', 'RC_', 'CCC_')) or name in
                        ('CC', 'CXX', 'LD', 'CROSS_CLANG', 'CROSS_EXTRA_FLAGS', 'DARWIN_TRIPLE',
                         'XNU_CLANG_DROP_FLAGS')},
    }
    # ld64 must be built with LTO support on Linux; keep it separate from the
    # installed non-LTO toolchain and include its identity in cache validation.
    lto_linker = os.environ.get('UNIXNU_LTO_LD') if os.uname().sysname == 'Linux' and options.lto else None
    library_path = None
    if lto_linker:
        linker_path = Path(lto_linker).resolve(strict=True)
        inputs['linux_lto_linker'] = {'path': str(linker_path), 'sha256': file_hash(linker_path)}
    if lto_linker and os.environ.get('LIBLTO'):
        library_path = Path(os.environ['LIBLTO']).resolve(strict=True)
        inputs['linux_lto_library'] = {'path': str(library_path), 'sha256': file_hash(library_path)}
    if reusable(final, cache_record, inputs):
        print(f'reference inputs and digest match ({mode}): {final}')
        return
    # Separate workspaces prevent non-LTO objects and stale patched sources from
    # being reused after a mode, source, SDK, archive or compiler change.
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    output = build_root / f'{mode}-{key[:16]}'
    output.mkdir(parents=True, exist_ok=True)
    (output / 'inputs.json').write_text(json.dumps(inputs, indent=2) + '\n')
    source = output / 'source'
    if not source.exists():
        shutil.copytree(root / '.cache/xnu-work', source, symlinks=True,
                        ignore=shutil.ignore_patterns('.git'))
        # The shared tree currently has this observation hook at file scope. The
        # reference build disables observation hooks; repair only its private copy.
        sleh = source / 'osfmk/arm64/sleh.c'
        text = sleh.read_text()
        misplaced = '\n\tboot_progress_user_breakpoint(state, esr);\n#if __has_feature(ptrauth_calls)'
        if misplaced in text:
            sleh.write_text(text.replace(misplaced, '\n#if __has_feature(ptrauth_calls)', 1))
        manifest = {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in source.rglob('*') if p.is_file()}
        (output / 'source-sha256.json').write_text(json.dumps(manifest, indent=2) + '\n')
    args = reference_arguments(native_argv, source, output, mode, ios)
    if lto_linker:
        # The Linux toolchain's ld64 is built without LTO support.  Select the
        # separately built LTO ld64 for this comparison link only.
        driver = output / 'linux-lto-link.py'
        driver.write_text(
            'import os,sys\n'
            'os.execvp("xcrun", ["xcrun", "clang++", "-nostdlib", '
            + repr('-fuse-ld=' + str(linker_path)) + ', *sys.argv[1:]])\n'
        )
        args.append(f'LD={os.sys.executable} {driver}')
        if library_path:
            env['LIBLTO'] = str(library_path)
    (output / f'{mode}-command.json').write_text(json.dumps(args, indent=2) + '\n')
    with (output / f'{mode}-build.log').open('w') as log:
        result = subprocess.run(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
    print('RELEASE reference exit', result.returncode, 'log', output / f'{mode}-build.log', flush=True)
    # The bring-up patch calls native hooks from the kernel core behind weak_import declarations; on arm64e
    # the authenticated pointer of an undefined weak symbol fails the link. The private copy stubs them: this
    # comparison kernel never runs, the prelink step reads its layout.
    build_log = (output / f'{mode}-build.log').read_text()
    require_link_phase(output / f'{mode}-obj/RELEASE_ARM64_BCM2837', options.lto,
                       result.returncode, build_log, output / f'{mode}-build.log')
    stub_names = sorted(set(re.findall(
        r'^\s+"(_(?:native_[a-z0-9_]+|boot_log_[a-z0-9_]+|boot_cache_input_capture'
        r'|uke_boot_stage(?:_bind|_unbind)?|sheng_[a-z0-9_]+|uke_[a-z0-9_]+|boot_flight_[a-z0-9_]+'
        r'|__ubsan_[a-z0-9_]+|__zone_site_register))"',
        build_log, re.M)))
    if stub_names:
        stubs = []
        for name in stub_names:
            cname = name[1:]
            if cname.startswith('__ubsan_') or cname == '__zone_site_register':
                # Instructions in the archives call these runtime functions; a data
                # symbol would not satisfy the branch relocations.
                stubs.append(f'void {cname}(void) {{}}\n')
            else:
                stubs.append(f'long {cname};\n')
        (output / 'native-stubs.c').write_text(''.join(stubs))
        iphoneos = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
        subprocess.run(['xcrun', 'clang', '-arch', 'arm64e', '-mkernel', '-isysroot', iphoneos, '-c',
                        '-o', str(output / 'native-stubs.o'), str(output / 'native-stubs.c')], check=True)
        at = next(i for i, a in enumerate(args) if a.startswith('LD_KERNEL_ARCHIVES='))
        args[at] += f' -Wl,-force_load,{output}/native-stubs.o'
    # Forced exports the built objects cannot provide: remove them from this private copy and link again
    # (the symbols are absent from the comparison kernel either way; the first link can stop exactly there,
    # and its file list is what names the objects that were built).
    objects = linked_objects(output / f'{mode}-obj/RELEASE_ARM64_BCM2837', options.lto)
    objects += archive_inputs(args, sdk)
    names = set()
    for i in range(0, len(objects), 100):
        listed = subprocess.run(['xcrun', 'nm', '-gUj', *objects[i:i + 100]], capture_output=True, text=True, check=True)
        names.update(symbol for symbol in listed.stdout.splitlines() if symbol.startswith('_') and ' ' not in symbol)
    removed = []
    for filename in ('Private.exports', 'Private.arm64.exports'):
        path = output / 'source/config' / filename
        lines = path.read_text().splitlines(keepends=True)
        rejected = {line.strip() for line in lines
                    if line.strip().startswith('_') and ':' not in line and not any(fnmatch.fnmatchcase(n, line.strip()) for n in names)}
        removed.extend(sorted(rejected))
        path.write_text(''.join(line for line in lines if line.strip() not in rejected))
    record = output / 'omitted-unavailable-forced-exports.json'
    previous = json.loads(record.read_text()) if record.exists() else []
    record.write_text(json.dumps(sorted(set(previous + removed)), indent=2) + chr(10))
    print('removed', len(removed), 'unavailable forced exports; linking again')
    with (output / f'{mode}-build.log').open('a') as log:
        result = subprocess.run(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
    print('RELEASE reference exit', result.returncode, 'log', output / f'{mode}-build.log', flush=True)
    if result.returncode:
        raise SystemExit(result.returncode)
    built = output / f'{mode}-obj/RELEASE_ARM64_BCM2837/mach.release.bcm2837.unstripped'
    temporary = final.with_suffix('.tmp')
    shutil.copyfile(built, temporary)
    os.replace(temporary, final)
    cache_record.write_text(json.dumps({'inputs': inputs, 'sha256': file_hash(final),
                                  'build': str(output)}, indent=2) + '\n')
    print('reference', final)


if __name__ == '__main__':
    main()
