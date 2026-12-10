"""Host-side regression tests for game loading and task shutdown."""
import ast
import asyncio
from pathlib import Path
import unittest
from unittest.mock import Mock, AsyncMock
from types import SimpleNamespace

SOFTWARE = Path(__file__).resolve().parents[1] / "software"


def load_method(path, name, namespace):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    method = next(node for node in ast.walk(tree)
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.name == name)
    exec(compile(ast.Module(body=[method], type_ignores=[]),
                 str(path), "exec"), namespace)
    return namespace[name]


def load_task_helpers():
    namespace = {"asyncio": asyncio}
    for name in ("await_game_task", "cancel_game_task"):
        load_method(SOFTWARE / "bsides.py", name, namespace)
    return SimpleNamespace(**namespace)


class CountingTask(asyncio.Task):
    def __init__(self, coroutine):
        super().__init__(coroutine)
        self.cancel_calls = 0

    def cancel(self, *args, **kwargs):
        self.cancel_calls += 1
        return super().cancel(*args, **kwargs)


class GameLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_waits_for_tasks(self):
        for name in ("flappy", "pacman", "snake", "tetris", "pong", "tictactoe"):
            with self.subTest(game=name):
                stopped = []
                async def worker(delay):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        for _ in range(delay):
                            await asyncio.sleep(0)
                        stopped.append(True)

                game = Mock()
                game.running = True
                multiplayer = name in ("pong", "tictactoe")
                tasks = [CountingTask(worker(delay))
                         for delay in ((1, 4) if multiplayer else (1,))]
                deinit_counts = []
                uart = game.uart
                if multiplayer:
                    game._tasks = tasks
                    game.uart.deinit.side_effect = lambda: deinit_counts.append(len(stopped))
                else:
                    game._task = tasks[0]
                await asyncio.sleep(0)
                stop = load_method(SOFTWARE / "games" / (name + ".py"),
                                   "_stop", {"asyncio": asyncio, "bsides": load_task_helpers()})
                await stop(game)
                self.assertFalse(game.running)
                self.assertTrue(all(task.done() for task in tasks))
                self.assertEqual([task.cancel_calls for task in tasks], [1] * len(tasks))
                self.assertEqual(len(stopped), len(tasks))
                if multiplayer:
                    self.assertEqual(game._tasks, ())
                    uart.deinit.assert_called_once()
                    self.assertEqual(deinit_counts, [len(tasks)])
                else:
                    self.assertIsNone(game._task)


    async def test_task_helpers_handle_completed_and_failed_tasks(self):
        helpers = load_task_helpers()
        await helpers.await_game_task(None)
        await helpers.cancel_game_task(None)

        async def succeed():
            return 42

        completed = asyncio.create_task(succeed())
        await completed
        await helpers.cancel_game_task(completed)
        self.assertEqual(completed.result(), 42)

        async def fail():
            raise RuntimeError("game task failed")

        failed = asyncio.create_task(fail())
        await asyncio.sleep(0)
        with unittest.mock.patch("builtins.print") as log:
            await helpers.await_game_task(failed)
        self.assertTrue(failed.done())
        self.assertIn("game task failed", str(log.call_args_list))

    async def test_partial_multiplayer_start_releases_resources(self):
        for name in ("pong", "tictactoe"):
            for failure in ("render", "second task"):
                with self.subTest(game=name, failure=failure):
                    helpers = load_task_helpers()
                    game = Mock()
                    game._tasks = []
                    game.uart = None
                    game.running = True
                    uart = Mock()
                    machine = SimpleNamespace(UART=Mock(return_value=uart), Pin=Mock())

                    async def worker():
                        await asyncio.Event().wait()

                    game._loop = worker
                    game._rx = worker
                    tasks = []

                    def create_task(coro):
                        if tasks:
                            coro.close()
                            raise RuntimeError("second task")
                        task = CountingTask(coro)
                        tasks.append(task)
                        return task

                    if failure == "render":
                        game.render.side_effect = RuntimeError("render")
                    namespace = {"machine": machine, "UART_ID": 1,
                                 "UART_BAUD": 9600, "UART_TX": 0, "UART_RX": 1,
                                 "asyncio": SimpleNamespace(create_task=create_task),
                                 "bsides": helpers}
                    path = SOFTWARE / "games" / (name + ".py")
                    start = load_method(path, "start", namespace)
                    stop = load_method(path, "_stop", namespace)
                    with self.assertRaisesRegex(RuntimeError, failure):
                        await start(game)
                    uart.deinit.side_effect = lambda: self.assertTrue(
                        all(task.done() for task in tasks))
                    await stop(game)
                    uart.deinit.assert_called_once()
                    self.assertIsNone(game.uart)
                    self.assertEqual(game._tasks, ())
                    self.assertEqual([task.cancel_calls for task in tasks], [1] * len(tasks))


class GameRegistryTests(unittest.IsolatedAsyncioTestCase):
    def test_registry_matches_bundled_modules(self):
        tree = ast.parse((SOFTWARE / "bsides.py").read_text(encoding="utf-8"))
        registry = next(node for node in tree.body
                        if isinstance(node, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "GAMES"
                                for t in node.targets))
        games = ast.literal_eval(registry.value)
        self.assertIsInstance(games, tuple)
        modules = [module for _, module in games]
        bundled_modules = {p.stem for p in (SOFTWARE / "games").glob("*.py")
                           if not p.name.startswith("_")}
        self.assertEqual(set(modules), bundled_modules)
        self.assertEqual(len(modules), len(set(modules)))


    async def test_menu_defers_import_until_selection(self):
        path = SOFTWARE / "bsides.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body
                 if (isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "GAMES"
                             for t in node.targets))
                 or (isinstance(node, ast.ClassDef)
                     and node.name == "GamesScreen")]

        class ListScreen:
            def __init__(self, oled, title, items):
                self.oled = oled
                self.items = items
                self.headerwriter = Mock()

        oled = Mock()
        game = Mock()
        game.GameScreen.return_value = object()
        calls = []

        def import_game(name, *args):
            calls.append(name)
            self.assertEqual(oled.show.call_count, 1)
            return game

        namespace = {"ListScreen": ListScreen, "__import__": import_game}
        exec(compile(ast.Module(body=nodes, type_ignores=[]),
                     str(path), "exec"), namespace)
        screen = namespace["GamesScreen"](oled)
        self.assertEqual(calls, [])
        self.assertIs(screen.items, namespace["GAMES"])
        self.assertIs(await screen.on_select(3), game.GameScreen.return_value)
        self.assertEqual(calls, ["games.snake"])
        game.GameScreen.assert_called_once_with(oled)

        def broken_import(*args):
            raise ImportError("broken game")

        namespace["__import__"] = broken_import
        self.assertIs(await screen.on_select(0), screen)

        namespace["__import__"] = lambda *args: game
        game.GameScreen.return_value = SimpleNamespace(
            start=AsyncMock(side_effect=RuntimeError("startup failed")),
            _stop=AsyncMock())
        self.assertIs(await screen.on_select(0), screen)
        game.GameScreen.return_value._stop.assert_awaited_once()

        # Missing entry point and constructor failures must also be contained.
        namespace["__import__"] = lambda *args: SimpleNamespace()
        self.assertIs(await screen.on_select(0), screen)

        namespace["__import__"] = lambda *args: game
        game.GameScreen.side_effect = RuntimeError("constructor failed")
        self.assertIs(await screen.on_select(0), screen)
        game.GameScreen.side_effect = None

        # A broken optional game must not break recovery itself.
        for cleanup in ({}, {"_stop": AsyncMock(side_effect=RuntimeError("cleanup failed"))}):
            with self.subTest(cleanup=cleanup):
                game.GameScreen.return_value = SimpleNamespace(
                    start=AsyncMock(side_effect=RuntimeError("startup failed")),
                    **cleanup)
                with unittest.mock.patch("builtins.print") as log:
                    self.assertIs(await screen.on_select(0), screen)
                self.assertIn("startup failed", str(log.call_args_list))
                if cleanup:
                    cleanup["_stop"].assert_awaited_once()
                    self.assertIn("cleanup failed", str(log.call_args_list))


if __name__ == "__main__":
    unittest.main()
