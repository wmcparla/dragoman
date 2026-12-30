"""The session on a switch's SSH command line (agent/clishell.py) with a switch that is slow, or that never ends."""
import asyncio
import contextlib
import tempfile
import threading
import unittest
from unittest import mock

import asyncssh

import tests.util
import clishell
from clishell import Cli
import edgeswitch
import fastiron
import sg350


class Screen:
    """What a switch sends: a piece every so many seconds."""
    def __init__(self, pieces, every):
        self.pieces, self.every = iter(pieces), every

    async def read(self, _):
        await asyncio.sleep(self.every)
        return next(self.pieces)


def session(pieces, every, timeout):
    cli = sg350.Cli(mock.Mock(stdout=Screen(pieces, every)), timeout=timeout)
    cli.host = "sw"
    return cli


def forever():
    while True:
        yield "x"


class Slow(unittest.TestCase):
    def test_an_answer_that_never_ends(self):
        with mock.patch.object(clishell, "ANSWER_MAX", 0.5, create=True), self.assertRaisesRegex(ConnectionError, "end of its answers"):
            asyncio.run(asyncio.wait_for(session(forever(), 0.05, 5).run("show vlan"), 10))

    def test_a_long_answer_may_take_many_times_the_wait_for_a_piece(self):
        lines = [f"line {n}\r\n" for n in range(30)]
        with mock.patch.object(clishell, "ANSWER_MAX", 20, create=True):
            out = asyncio.run(session(["show vlan\r\n", *lines, "sw#"], 0.05, 0.4).run("show vlan"))
        self.assertEqual(len(out.splitlines()), 30)

    def test_the_time_is_for_each_command_of_a_change(self):
        async def change():
            cli = session([piece for _ in range(6) for piece in ("show vlan\r\n", "sw#")], 0.1, 5)
            for _ in range(6):
                await cli.run("show vlan")
        with mock.patch.object(clishell, "ANSWER_MAX", 0.8, create=True):
            asyncio.run(change())

    def test_a_silent_switch_is_still_given_up_after_one_wait(self):
        with self.assertRaisesRegex(ConnectionError, "stopped answering"):
            asyncio.run(session(["x"], 3, 0.1).run("show vlan"))


class Order(unittest.TestCase):
    def test_the_neighbours_are_asked_for_last(self):
        """Their text is not the switch's: nothing that is read in the session may follow it."""
        for backend, name, lldp in ((fastiron.FastIronBackend, "FASTIRON", fastiron.LLDP), (sg350.SG350Backend, "SG350", sg350.LLDP),
                                    (edgeswitch.EdgeSwitchBackend, "EDGESWITCH", edgeswitch.LLDP)):
            env = {f"{name}_HOST": "192.0.2.10", f"{name}_USER": "u", f"{name}_PW": "p", f"{name}_UPLINK": "1", f"{name}_POE": "1"}
            with self.subTest(name), tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", env):
                b = backend(d)
                with mock.patch.object(b, "_get", side_effect=ConnectionError) as get, self.assertRaises(ConnectionError):
                    b.read_state()
                commands = get.call_args.args[0]
                self.assertEqual((commands.index(lldp), commands.count(lldp)), (len(commands) - 1, 1))


class Hostile(unittest.TestCase):
    """The whole backend, on a switch that lets the agent in."""
    def held(self, shell):
        """Whether a read is still going on after 10 seconds, and what it raised."""
        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return False
        loop, ready, port = asyncio.new_event_loop(), threading.Event(), []

        async def serve():
            server = await asyncssh.create_server(Server, "127.0.0.1", 0, process_factory=shell,
                                                  server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")])
            port.append(server.sockets[0].getsockname()[1])
            ready.set()
        loop.create_task(serve())
        threading.Thread(target=loop.run_forever, daemon=True).start()
        ready.wait(10)

        async def stop():
            rest = asyncio.all_tasks() - {asyncio.current_task()}
            for task in rest:
                task.cancel()
            await asyncio.gather(*rest, return_exceptions=True)
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)
        self.addCleanup(lambda: asyncio.run_coroutine_threadsafe(stop(), loop).result(5))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        with mock.patch.dict("os.environ", {"SG350_HOST": "127.0.0.1", "SG350_PORT": str(port[0]), "SG350_USER": "u", "SG350_PW": "p",
                                            "SG350_UPLINK": "1"}):
            b, said = sg350.SG350Backend(d.name), []

        def read():
            try:
                b.read_state()
            except Exception as exc:
                said.append(exc)
        t = threading.Thread(target=read, daemon=True)
        t.start()
        t.join(10)
        return t.is_alive(), said

    def test_a_character_now_and_then(self):
        async def shell(p):
            with contextlib.suppress(asyncssh.Error, OSError):
                p.stdout.write("\r\nsw#")
                while True:
                    p.stdout.write("x")
                    await asyncio.sleep(0.1)
        with mock.patch.object(clishell, "ANSWER_MAX", 1, create=True):
            held, said = self.held(shell)
        self.assertFalse(held)
        self.assertIsInstance(said[0], ConnectionError)

    def test_every_answer_just_in_time(self):
        """The limit is for the whole read, not only for each of its commands."""
        async def shell(p):
            with contextlib.suppress(asyncssh.Error, OSError, asyncssh.BreakReceived):
                p.stdout.write("\r\nsw#")
                while line := await p.stdin.readline():
                    await asyncio.sleep(0.7)
                    p.stdout.write(f"{line.strip()}\r\n{'% bad' if 'show' not in line else 'nothing'}\r\nsw#")
        with mock.patch.object(clishell, "ANSWER_MAX", 1, create=True):
            held, said = self.held(shell)
        self.assertFalse(held)
        self.assertIn("end of its answers", str(said[0]))

    def test_a_session_the_switch_does_not_close(self):
        class Process(mock.Mock):
            """As asyncssh has it: `async with` waits for the other end to close as well."""
            async def wait_closed(self):
                await asyncio.Event().wait()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                await self.wait_closed()

        class Opening:
            def __await__(self):
                return asyncio.sleep(0, Process()).__await__()

            async def __aenter__(self):
                return await self

            async def __aexit__(self, *_):
                await Process().wait_closed()

        class Conn:
            def create_process(self, **_):
                return Opening()

        @contextlib.asynccontextmanager
        async def connected(*_, **__):
            yield Conn()

        async def leave():
            with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {
                    "SG350_HOST": "127.0.0.1", "SG350_USER": "u", "SG350_PW": "p", "SG350_UPLINK": "1"}):
                b = sg350.SG350Backend(d)
                b.pins = mock.Mock(ssh=connected)
                with mock.patch.object(Cli, "start", mock.AsyncMock()):
                    async with b._login(Cli):
                        raise ConnectionError("the switch stopped answering")
        with mock.patch.object(clishell, "CLOSE_TIMEOUT", 0.1, create=True), self.assertRaisesRegex(ConnectionError, "stopped answering"):
            asyncio.run(asyncio.wait_for(leave(), 5))


if __name__ == "__main__":
    unittest.main()
