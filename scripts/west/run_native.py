# Copyright (c) 2026 Nordic Semiconductor ASA
#
# SPDX-License-Identifier: LicenseRef-Nordic-5-Clause

import argparse
import os
import signal
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import List, Optional

from west import log
from west.commands import WestCommand

NETNS_NAME = 'matter-app'
VETH_APP = 'veth-app'
VETH_HOST = 'veth-br'
# Addresses of the application side (index 0) and the host side (index 1) of the veth pair.
IPV4 = ('10.10.10.2/24', '10.10.10.1/24')
IPV6 = ('fd00:0:1:1::2/64', 'fd00:0:1:1::1/64')
# Variables kept when the application is started through sudo, so that the UART terminal can be attached.
PRESERVED_ENV = ('DISPLAY', 'XAUTHORITY', 'TERM')
BUILD_HINT = 'west build -b native_sim/native/64 -- -DSNIPPET=native-sim'


def find_build_dir(build_dir: Optional[str]) -> Path:
    """Resolve the build directory the same way as `west build -d` does."""
    if build_dir:
        return Path(build_dir).absolute()
    if (Path.cwd() / 'CMakeCache.txt').exists():
        return Path.cwd()
    return Path.cwd() / 'build'


def find_executable(build_dir: Path) -> Optional[Path]:
    """Find zephyr.exe in a single-image or a sysbuild build directory."""
    candidates = [build_dir / 'zephyr' / 'zephyr.exe'] + \
        sorted(build_dir.glob('*/zephyr/zephyr.exe'))
    return next((path for path in candidates if path.is_file()), None)


class RunNative(WestCommand):

    def __init__(self):
        super().__init__(
            'run-native',
            'Run a Matter application built for native_sim',
            dedent('''
            Run a Matter application built for native_sim in an isolated network namespace.

            The command is intended for testing purposes only. It does not replace
            testing on real hardware.'''))

    def do_add_parser(self, parser_adder):
        parser = parser_adder.add_parser(self.name,
                                         help=self.help,
                                         formatter_class=argparse.RawDescriptionHelpFormatter,
                                         description=self.description)
        parser.add_argument(
            '-d', '--build-dir', help='Build directory to run the application from. Default is "build".')
        parser.add_argument('--no-netns', action='store_true',
                            help='Run the application directly on the host network instead of in the network namespace.')
        parser.add_argument('--teardown', action='store_true',
                            help=f'Delete the "{NETNS_NAME}" network namespace and exit.')
        parser.add_argument('app_args', nargs=argparse.REMAINDER, metavar='-- app_args',
                            help='Arguments passed to the native_sim application.')
        return parser

    def do_run(self, args, unknown_args):
        if not sys.platform.startswith('linux'):
            log.die(
                'Only Linux hosts are currently supported.')

        if args.teardown:
            self.teardown_netns()
            return

        build_dir = find_build_dir(args.build_dir)
        exe = find_executable(build_dir)
        if exe is None:
            log.err(
                f'No native_sim binary found in {build_dir}. Build it first with: {BUILD_HINT}')
            sys.exit(1)

        app_args = args.app_args[1:] if args.app_args[:1] == [
            '--'] else args.app_args
        if not any(arg.startswith('-flash') for arg in app_args):
            app_args.insert(0, f'-flash={exe.parent / "flash.bin"}')

        netns_created = False
        returncode = 130
        try:
            if args.no_netns:
                cmd = [str(exe)] + app_args
            else:
                netns_created = self.ensure_netns()
                cmd = (self.sudo() + ['ip', 'netns', 'exec', NETNS_NAME] + self.drop_privileges() + [str(exe)] +
                       app_args)

            log.inf(f'Running {exe}')
            # Ctrl+C is delivered to the whole foreground process group, so the application stops on its own.
            # Use a no-op handler here to keep waiting for the application and then clean up. SIG_IGN is not
            # used because child processes would inherit it and ignore Ctrl+C as well.
            previous_handler = signal.signal(signal.SIGINT, lambda signum, frame: None)
            try:
                returncode = subprocess.run(cmd, cwd=exe.parent).returncode
            finally:
                signal.signal(signal.SIGINT, previous_handler)
        except KeyboardInterrupt:
            pass
        finally:
            if netns_created:
                log.inf(f'Deleting the "{NETNS_NAME}" network namespace')
                self.teardown_netns()

        sys.exit(returncode)

    @staticmethod
    def sudo() -> List[str]:
        return [] if os.geteuid() == 0 else ['sudo']

    @staticmethod
    def drop_privileges() -> List[str]:
        """Run the application as the current user, so the files it creates stay removable."""
        if os.geteuid() == 0:
            return []
        env = [
            f'{name}={os.environ[name]}' for name in PRESERVED_ENV if name in os.environ]
        return ['setpriv', '--reuid', str(os.getuid()), '--regid', str(os.getgid()), '--init-groups', 'env'] + env

    def run_root(self, *cmd: str, netns: bool = False, check: bool = True):
        prefix = self.sudo() + (['ip', 'netns', 'exec',
                                 NETNS_NAME] if netns else [])
        subprocess.run(prefix + list(cmd), check=check,
                       stderr=None if check else subprocess.DEVNULL)

    def ensure_netns(self) -> bool:
        """Create the network namespace if needed. Return True if it was created by this call."""
        if Path('/run/netns', NETNS_NAME).exists():
            return False

        # IPv6 Duplicate Address Detection keeps a new address tentative for about a second, and Matter
        # starts advertising over mDNS immediately. Disable it and add addresses with 'nodad'.
        log.inf(
            f'Creating the "{NETNS_NAME}" network namespace (root privileges are required)')
        try:
            self.run_root('ip', 'netns', 'add', NETNS_NAME)
            self.run_root('ip', 'link', 'add', VETH_APP, 'type',
                          'veth', 'peer', 'name', VETH_HOST)
            self.run_root('ip', 'link', 'set', VETH_APP, 'netns', NETNS_NAME)
            for netns, iface, ipv4, ipv6 in ((False, VETH_HOST, IPV4[1], IPV6[1]),
                                             (True, VETH_APP, IPV4[0], IPV6[0])):
                self.run_root(
                    'sysctl', '-qw', f'net.ipv6.conf.{iface}.disable_ipv6=0', netns=netns)
                self.run_root(
                    'sysctl', '-qw', f'net.ipv6.conf.{iface}.accept_dad=0', netns=netns)
                self.run_root('ip', 'addr', 'add', ipv4,
                              'dev', iface, netns=netns)
                self.run_root('ip', '-6', 'addr', 'add', ipv6,
                              'dev', iface, 'nodad', netns=netns)
                self.run_root('ip', 'link', 'set', iface, 'up', netns=netns)
            self.run_root('ip', 'link', 'set', 'lo', 'up', netns=True)
        except subprocess.CalledProcessError:
            self.teardown_netns()
            log.die(f'Failed to create the "{NETNS_NAME}" network namespace')
        except KeyboardInterrupt:
            self.teardown_netns()
            raise

        log.inf(f'Host side: {VETH_HOST} {IPV6[1].split("/")[0]}. '
                f'Run chip-tool on the host over it or with: sudo ip netns exec {NETNS_NAME} chip-tool ...')
        return True

    def teardown_netns(self):
        # Deleting the namespace also removes the veth pair. The host interface is deleted only
        # to clean up after a setup that failed before the pair was moved to the namespace.
        self.run_root('ip', 'netns', 'delete', NETNS_NAME, check=False)
        self.run_root('ip', 'link', 'delete', VETH_HOST, check=False)
