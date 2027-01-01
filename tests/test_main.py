import asyncio
from io import StringIO
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_nano
from server import download_worker
from server import state as server_state


class TestCloseTabMode(unittest.TestCase):
    def test_close_tab_mode_is_always_a_string(self):
        self.assertEqual(
            server_state._resolve_close_tab_mode({
                "close_tab_on_success": True,
                "close_tab_on": "enqueue",
            }),
            "enqueue",
        )
        self.assertEqual(
            server_state._resolve_close_tab_mode({
                "close_tab_on_success": True,
                "close_tab_on": "invalid",
            }),
            "none",
        )
        self.assertEqual(
            server_state._resolve_close_tab_mode({
                "close_tab_on_success": False,
                "close_tab_on": "download",
            }),
            "none",
        )


class TestExtensionConnectionWait(unittest.IsolatedAsyncioTestCase):
    async def test_registering_extension_releases_wait(self):
        with patch.object(server_state, "extension_clients", set()), patch.object(
            server_state, "extension_clients_lock", asyncio.Lock()
        ), patch.object(
            server_state, "extension_connected_event", asyncio.Event()
        ):
            await server_state.register_extension(object())
            self.assertTrue(await server_state.wait_for_extension(timeout=0.01))

    async def test_wait_returns_false_after_timeout(self):
        with patch.object(
            server_state, "extension_connected_event", asyncio.Event()
        ):
            self.assertFalse(await server_state.wait_for_extension(timeout=0.001))


class TestEnqueueCloseTabCommand(unittest.IsolatedAsyncioTestCase):
    async def test_enqueue_mode_sends_extension_action(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        with patch.object(app_nano.state, "queue", asyncio.Queue()), patch.object(
            app_nano.state, "CLOSE_TAB_MODE", "enqueue"
        ), patch.object(app_nano.db, "get_status", return_value=None), patch.object(
            app_nano.db, "is_done", return_value=False
        ), patch.object(app_nano.db, "add_video", return_value=True), patch.object(
            app_nano, "send_extension_command", new=AsyncMock(return_value={"success": True})
        ) as send_command:
            result = await app_nano._enqueue_url(url)

        self.assertEqual(result["status"], "queued")
        send_command.assert_awaited_once_with({"action": "closeTab", "url": url})


class TestAppNano(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app_nano.app, headers={'host': '127.0.0.1'})

    def test_enqueuing_single_url_works(self):
        response = self.client.post(
            '/enqueue',
            json={'url': 'https://www.youtube.com/watch?v=dyKgT7EOpKU'},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn(payload['status'], {'queued', 'already_exists'})
        self.assertEqual(
            payload['url'],
            'https://www.youtube.com/watch?v=dyKgT7EOpKU',
        )

    def test_command_unknown_command_is_rejected(self):
        response = self.client.post('/command', json={'cmd': 'not-a-command'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'unknown_command')

    def test_ytdlp_runtime_uses_env_config(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = pathlib.Path(tmp_dir) / 'node.exe'
            runtime.touch()

            with patch.dict(os.environ, {'TEST_JS_RUNTIME': str(runtime)}):
                args = download_worker._build_ytdlp_auth_args({
                    'js_runtime_loc': '.env/TEST_JS_RUNTIME',
                })

                self.assertEqual(
                    args,
                    [
                        '--js-runtimes', f'node:{runtime}',
                        '--remote-components', 'ejs:github',
                        '--extractor-args',
                        'youtube:player_client=default,-web_embedded',
                    ],
                )


    def test_try_get_title_uses_cached_title_lookup(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch(
            'server.download_worker._load_title_from_database',
            return_value='Cached title',
        ) as load_title:
            title = app_nano._try_get_title(url)

        self.assertEqual(title, 'Cached title')
        load_title.assert_called_once_with(url)

    def test_try_get_title_logs_expected_cache_errors(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch(
            'server.download_worker._load_title_from_database',
            side_effect=ValueError('invalid cached data'),
        ), patch('builtins.print') as log:
            title = app_nano._try_get_title(url)

        self.assertIsNone(title)
        log.assert_called_once_with(
            '[SYSTEM] Error occurred while trying to get title: invalid cached data',
        )

    def test_try_get_title_fetches_and_caches_missing_title(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch(
            'server.download_worker._load_title_from_database',
            return_value=None,
        ), patch(
            'server.download_worker._fetch_video_title',
            return_value='Fetched title',
        ) as fetch_title, patch(
            'server.download_worker._write_title_to_database',
        ) as write_title, patch('builtins.print'):
            title = app_nano._try_get_title(url, fetch=True)

        self.assertEqual(title, 'Fetched title')
        fetch_title.assert_called_once_with(url)
        write_title.assert_called_once_with(url, 'Fetched title')

    def test_try_get_title_returns_none_when_fetch_falls_back_to_url(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch(
            'server.download_worker._load_title_from_database',
            return_value=None,
        ), patch(
            'server.download_worker._fetch_video_title',
            return_value=url,
        ), patch(
            'server.download_worker._write_title_to_database',
        ) as write_title, patch('builtins.print'):
            title = app_nano._try_get_title(url, fetch=True)

        self.assertIsNone(title)
        write_title.assert_not_called()

    def test_queue_overview_passes_url_to_title_lookup(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Cached title') as get_title, \
                patch('builtins.input'), patch('app_nano.sys.exit'):
            app_nano._parse_args(['--queue'])

        get_title.assert_called_once_with(url, fetch=False)

    def test_queue_fetch_mode_requests_missing_titles(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Fetched title') as get_title, \
                patch('builtins.input'), patch('app_nano.sys.exit'):
            app_nano._parse_args(['--queue', 'fetch'])

        get_title.assert_called_once_with(url, fetch=True)

    def test_no_server_argument_is_parsed(self):
        args = app_nano._parse_args(['--no-server'])

        self.assertTrue(args.no_server)

    def test_existing_file_cli_flags_override_config(self):
        cases = (
            (
                ['--skip_existings'],
                {'skip_existing': False, 'overwrite_existing': True},
                {'skip_existing': True, 'overwrite_existing': True},
            ),
            (
                ['--overwrite_existing'],
                {'skip_existing': True, 'overwrite_existing': False},
                {'skip_existing': False, 'overwrite_existing': True},
            ),
            (
                ['--no_override_existing'],
                {'skip_existing': False, 'overwrite_existing': True},
                {'skip_existing': False, 'overwrite_existing': False},
            ),
        )
        for argv, initial, expected in cases:
            with self.subTest(argv=argv), patch.dict(
                app_nano.CONFIG, initial, clear=False
            ):
                args = app_nano._parse_args(argv)
                app_nano._apply_existing_cli_options(args)
                self.assertEqual(
                    {
                        "skip_existing": app_nano.CONFIG["skip_existing"],
                        "overwrite_existing": app_nano.CONFIG["overwrite_existing"],
                    },
                    expected,
                )

    def test_no_server_downloads_persisted_queue_without_extension_wait(self):
        urls = ['video-1', 'video-2']
        worker_calls = []

        async def worker(queue, wait_for_extension):
            worker_calls.append(wait_for_extension)
            while not queue.empty():
                queue.get_nowait()
                queue.task_done()

        with patch.object(app_nano.db, 'reset_interrupted') as reset_interrupted, \
                patch.object(app_nano.db, 'get_queued', return_value=urls), \
                patch.object(app_nano.queue_manager, 'worker', side_effect=worker):
            asyncio.run(app_nano._run_without_server())

        reset_interrupted.assert_called_once_with()
        self.assertEqual(worker_calls, [False])
        self.assertEqual(app_nano.state.queue.qsize(), 0)

    def test_no_server_does_not_start_worker_for_empty_queue(self):
        with patch.object(app_nano.db, 'reset_interrupted') as reset_interrupted, \
                patch.object(app_nano.db, 'get_queued', return_value=[]), \
                patch.object(app_nano.queue_manager, 'worker') as worker:
            asyncio.run(app_nano._run_without_server())

        reset_interrupted.assert_called_once_with()
        worker.assert_not_called()

    def test_get_titles_takes_precedence_when_combined_with_queue(self):
        for argv in (['-q', '-gt'], ['-gt', '-q']):
            with self.subTest(argv=argv), \
                    patch('app_nano._queue_get_titles') as get_titles, \
                    patch.object(app_nano.db, 'get_queued') as get_queued:
                with self.assertRaises(SystemExit):
                    app_nano._parse_args(argv)

            get_titles.assert_called_once_with()
            get_queued.assert_not_called()

    def test_queue_get_titles_uses_parallel_fetcher(self):
        urls = ['video-1', 'video-2']
        titles = {'video-1': 'Title 1', 'video-2': None}
        from server.select import _fetch_titles_in_parallel

        with patch.object(app_nano.db, 'get_queued', return_value=urls), \
                patch(
                    'server.select._fetch_titles_in_parallel',
                    wraps=_fetch_titles_in_parallel,
                ) as fetch_titles, \
                patch(
                    'app_nano._try_get_title',
                    side_effect=lambda url, fetch: titles[url],
                ) as get_title, \
                patch('server.select._tqdm', side_effect=lambda futures, **_kwargs: futures), \
                patch('builtins.print') as print_output:
            app_nano._queue_get_titles()

        fetch_titles.assert_called_once()
        self.assertEqual(fetch_titles.call_args.args[0], urls)
        get_title.assert_has_calls(
            [
                unittest.mock.call('video-1', fetch=True),
                unittest.mock.call('video-2', fetch=True),
            ],
            any_order=True,
        )
        print_output.assert_any_call(' - video-1: Title 1')
        print_output.assert_any_call(' - video-2: Title not found')

    def test_list_not_done_entries_uses_parallel_title_fetcher(self):
        urls = [
            'https://www.youtube.com/watch?v=abcdefghijk',
            'https://www.youtube.com/watch?v=lmnopqrstuv',
        ]
        titles = {urls[0]: 'Title 1', urls[1]: None}
        from server.select import _fetch_titles_in_parallel

        statuses = {urls[0]: 'queued', urls[1]: 'failed'}
        with patch.object(app_nano.db, 'get_not_done', return_value=urls), \
                patch.object(
                    app_nano.db,
                    'get_status',
                    side_effect=lambda url: statuses[url],
                ), \
                patch(
                    'app_nano._fetch_titles_in_parallel',
                    wraps=_fetch_titles_in_parallel,
                ) as fetch_titles, \
                patch(
                    'app_nano._try_get_title',
                    side_effect=lambda url, fetch: titles[url],
                ) as get_title, \
                patch('server.select._tqdm', side_effect=lambda futures, **_kwargs: futures), \
                patch('builtins.print') as print_output:
            app_nano._list_not_done_entries()

        fetch_titles.assert_called_once()
        self.assertEqual(fetch_titles.call_args.args[0], urls)
        get_title.assert_has_calls(
            [
                unittest.mock.call(urls[0], fetch=True),
                unittest.mock.call(urls[1], fetch=True),
            ],
            any_order=True,
        )
        print_output.assert_any_call(
            f" - {urls[0].removeprefix('https://www.youtube.com/watch?v=')}: {'queued':>10} Title 1"
        )
        print_output.assert_any_call(
            f" - {urls[1].removeprefix('https://www.youtube.com/watch?v=')}: {'failed':>10} Title not found"
        )

    def test_reenqueue_search_handles_missing_titles_and_matches_url(self):
        urls = [
            'https://www.youtube.com/watch?v=abcdefghijk',
            'https://www.youtube.com/watch?v=lmnopqrstuv',
        ]

        with patch.object(app_nano.db, 'get_not_done', return_value=urls), \
                patch.object(app_nano.db, 'get_status', return_value='failed'), \
                patch(
                    'app_nano._fetch_titles_in_parallel',
                    return_value=[None, 'Known title'],
                ), \
                patch('builtins.input', return_value='abcdefghijk'), \
                patch(
                    'app_nano.asyncio.run',
                    side_effect=lambda coroutine: coroutine.close(),
                ), \
                patch('app_nano._enqueue_url', new=AsyncMock()) as enqueue:
            app_nano._reenqueue_not_done_entries()

        enqueue.assert_called_once_with(urls[0])

    def test_parallel_title_fetch_continues_after_fetch_failure(self):
        from server.select import _fetch_titles_in_parallel

        def fetch_title(url):
            if url == 'bad':
                raise RuntimeError('title unavailable')
            if url == 'missing':
                return None
            return 'Found title'

        with patch('server.select._tqdm', side_effect=lambda futures, **_kwargs: futures), \
                patch('builtins.print') as print_output:
            titles = _fetch_titles_in_parallel(
                ['bad', 'missing', 'found'],
                title_fetcher=fetch_title,
            )

        self.assertEqual(titles, [None, None, 'Found title'])
        print_output.assert_called_once_with(
            '[SELECT] Failed to fetch title for bad: title unavailable'
        )

    def test_title_fetch_timeout_kills_yt_dlp_and_returns_missing_title(self):
        class HangingProcess:
            def __init__(self):
                self.returncode = None
                self.finished = asyncio.Event()
                self.killed = False

            async def communicate(self):
                await self.finished.wait()
                return b'', b''

            def kill(self):
                self.killed = True
                self.returncode = -9
                self.finished.set()

        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        process = HangingProcess()
        with patch.object(
            download_worker,
            '_TITLE_FETCH_TIMEOUT_SECONDS',
            0.01,
        ), patch.object(
            download_worker,
            '_load_title_from_database',
            return_value=None,
        ), patch.object(
            download_worker.asyncio,
            'create_subprocess_exec',
            new=AsyncMock(return_value=process),
        ), patch('builtins.print'):
            title = asyncio.run(
                download_worker._fetch_video_title_async(url, conf_args=[])
            )

        self.assertEqual(title, url)
        self.assertTrue(process.killed)

    def test_mark_successful_entries_watched_runs_entries_in_parallel(self):
        entries = ['video-1', 'video-2']
        barrier = threading.Barrier(len(entries))

        auth_args = ['--cookies-from-browser', 'firefox']

        def mark_watched(_entry, _auth_args):
            barrier.wait(timeout=5)

        with patch.object(app_nano.db, 'get_successful', return_value=entries), \
                patch(
                    'server.download_worker._build_ytdlp_auth_args',
                    return_value=auth_args,
                ) as build_auth_args, \
                patch(
                    'server.download_worker._ytdlp_mark_watched',
                    side_effect=mark_watched,
                ), \
                patch('builtins.print'):
            app_nano._mark_successful_entries_watched()

        build_auth_args.assert_called_once_with(app_nano.CONFIG)

class TestQueueEditor(unittest.TestCase):
    def test_remove_requires_confirmation(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Video'), \
                patch('builtins.input', side_effect=['remove 0', 'n', 'exit']), \
                patch.object(app_nano.db, 'remove_from_queue') as remove:
            app_nano._edit_queue()

        remove.assert_not_called()

    def test_confirmed_remove_removes_selected_video(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Video'), \
                patch('builtins.input', side_effect=['remove 0', 'y', 'exit']), \
                patch.object(app_nano.db, 'remove_from_queue') as remove:
            app_nano._edit_queue()

        remove.assert_called_once_with(url)

    def test_invalid_index_does_not_remove_video_or_ask_confirmation(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Video'), \
                patch('builtins.input', side_effect=['remove 1', 'exit']) as user_input, \
                patch.object(app_nano.db, 'remove_from_queue') as remove:
            app_nano._edit_queue()

        remove.assert_not_called()
        self.assertEqual(user_input.call_count, 2)

    def test_img_with_unmatched_title_does_not_crash_or_open_thumbnail(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='Real title'), \
                patch('builtins.input', side_effect=['img 0_Dummy', 'exit']), \
                patch('app_nano.webbrowser.open') as open_thumbnail:
            app_nano._edit_queue()

        open_thumbnail.assert_not_called()

    def test_img_matches_a_single_word_from_the_title(self):
        url = 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(app_nano.db, 'get_queued', return_value=[url]), \
                patch('app_nano._try_get_title', return_value='A Real Dummy Title'), \
                patch('builtins.input', side_effect=['img 0_Dummy', 'exit']), \
                patch('app_nano.webbrowser.open') as open_thumbnail:
            app_nano._edit_queue()

        open_thumbnail.assert_called_once_with(
            'https://img.youtube.com/vi/abcdefghijk/maxresdefault.jpg'
        )


class TestRemoveOldFiles(unittest.TestCase):
    def test_parse_age_string_returns_seconds(self):
        self.assertEqual(app_nano.parse_age_string('2d12h'), 216000)
        self.assertEqual(app_nano.parse_age_string('45m'), 2700)
        self.assertEqual(app_nano.parse_age_string('30s'), 30)
        self.assertEqual(app_nano.parse_age_string('120'), 120)

    def test_parse_age_string_rejects_empty_input(self):
        with self.assertRaises(ValueError):
            app_nano.parse_age_string('')

    def test_move_old_files_uses_seconds_from_duration(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            now = 1_000_000
            old_file = pathlib.Path(tmp_dir) / 'old.mp4'
            recent_file = pathlib.Path(tmp_dir) / 'recent.mp4'
            old_file.touch()
            recent_file.touch()
            os.utime(old_file, (now - 3601, now - 3601))
            os.utime(recent_file, (now - 3599, now - 3599))

            with patch.dict(
                app_nano.CONFIG,
                {
                    'output_dir': tmp_dir,
                    'remove_old_age_seconds': 3600,
                },
                clear=False,
            ), patch('app_nano.time.time', return_value=now):
                app_nano.move_old_files(age_threshold_seconds='1h')

            self.assertTrue((pathlib.Path(tmp_dir) / 'old' / old_file.name).exists())
            self.assertTrue(recent_file.exists())

    def test_move_old_files_uses_configured_threshold_in_seconds(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            now = 1_000_000
            old_file = pathlib.Path(tmp_dir) / 'old.mp4'
            recent_file = pathlib.Path(tmp_dir) / 'recent.mp4'
            old_file.touch()
            recent_file.touch()
            os.utime(old_file, (now - 61, now - 61))
            os.utime(recent_file, (now - 59, now - 59))

            with patch.dict(
                app_nano.CONFIG,
                {
                    'output_dir': tmp_dir,
                    'remove_old_age_seconds': 60,
                },
                clear=False,
            ), patch('app_nano.time.time', return_value=now):
                app_nano.move_old_files()

            self.assertTrue((pathlib.Path(tmp_dir) / 'old' / old_file.name).exists())
            self.assertTrue(recent_file.exists())

class TestDownloadWorkerProgress(unittest.TestCase):
    def test_progress_bar_updates_are_capped_at_total(self):
        class FakeProgressBar:
            total = 10
            n = 0

            def update(self, amount):
                self.n += amount

        bar = FakeProgressBar()

        download_worker._update_progress_bar(bar, 7)
        download_worker._update_progress_bar(bar, 5)

        self.assertEqual(bar.n, bar.total)


class TestDownloadWorkerAsync(unittest.IsolatedAsyncioTestCase):
    async def test_ffmpeg_progress_runner_updates_time_based_progress(self):
        class FakeProgressBar:
            instance = None

            def __init__(self, total, **_kwargs):
                self.total = total
                self.n = 0
                FakeProgressBar.instance = self

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def update(self, amount):
                self.n += amount

        async def fake_stream(_cmd, on_progress):
            on_progress({"out_time_us": "5000000"})
            return 0, "", False

        with patch(
            "server.download_worker._run_ffmpeg_stream",
            new=AsyncMock(side_effect=fake_stream),
        ), patch("server.download_worker.tqdm", FakeProgressBar):
            result = await download_worker._run_ffmpeg_with_progress(
                ["ffmpeg"],
                10,
                "Loudness analysis",
            )

        self.assertEqual(result, (0, "", False))
        self.assertEqual(FakeProgressBar.instance.total, 10)
        self.assertEqual(FakeProgressBar.instance.n, 10)

    def test_remove_emojis_preserves_text_and_normalizes_spacing(self):
        cleaned = download_worker._remove_emojis(
            "  Road 🚀 Trip 🎉 — Summer 2026  "
        )
        self.assertEqual(cleaned, "Road Trip — Summer 2026")

    def test_download_args_remove_emojis_when_enabled(self):
        args = download_worker._build_download_args(
            "https://www.youtube.com/watch?v=abcdefghijk",
            "A 🎉 title",
            {
                "title_remove_emojis": True,
                "max_resolution": "1080p",
                "progress": False,
                "embed_metadata": True,
            },
            [],
            None,
            pathlib.Path("E:/downloads") / "%(title).150B.%(ext)s",
            "paths.txt",
        )

        self.assertIn("--replace-in-metadata", args)
        self.assertIn("title", args)
        self.assertIn(download_worker._EMOJI_RE.pattern, args)

    def test_format_percentage_supports_padding(self):
        self.assertEqual(download_worker._format_percentage(0.823, width=6), '82%   ')
        self.assertEqual(download_worker._format_percentage(1.0), '100%')

    async def test_run_ffmpeg_frame_progress_uses_supported_tqdm_format_fields(self):
        async def fake_stream(_cmd, on_progress):
            on_progress({'frame': '5'})
            return 0, '', False

        output = StringIO()
        with patch(
            'server.download_worker._run_ffmpeg_stream',
            new=AsyncMock(side_effect=fake_stream),
        ), patch('server.download_worker.sys.stdout', output):
            stats = await download_worker._run_ffmpeg(
                ['ffmpeg'],
                duration=1,
                total_frames=10,
            )

        self.assertEqual(stats['frames'], 5)
        self.assertIn('(-5 frames remaining)', output.getvalue())

    def test_size_tolerance_grows_per_30_minutes_and_is_capped(self):
        settings = download_worker._size_tolerance_settings({})

        self.assertAlmostEqual(download_worker._size_tolerance(0, settings), 0.05)
        self.assertAlmostEqual(download_worker._size_tolerance(1800, settings), 0.08)
        self.assertAlmostEqual(download_worker._size_tolerance(7200, settings), 0.17)
        self.assertAlmostEqual(download_worker._size_tolerance(18000, settings), 0.25)

    def test_size_tolerance_settings_use_percent_values(self):
        settings = download_worker._size_tolerance_settings({
            "base_size_tolerance": 4,
            "size_tolerance_per_30m": 5,
            "size_tolerance_max": 25,
        })

        self.assertAlmostEqual(download_worker._size_tolerance(0, settings), 0.04)
        self.assertAlmostEqual(download_worker._size_tolerance(1800, settings), 0.09)
        self.assertAlmostEqual(download_worker._size_tolerance(7200, settings), 0.24)
        self.assertAlmostEqual(download_worker._size_tolerance(18000, settings), 0.29)

    async def test_long_encode_accepts_output_within_time_based_size_tolerance(self):
        async def fake_encode(*_args, **kwargs):
            kwargs['out_path'].write_bytes(b'x' * 1090)
            return {
                'aborted': False,
                'projected': 1090,
                'fraction': 1.0,
                'size': 1090,
                'frames': 1000,
                'wall': 3600,
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            out_path = pathlib.Path(tmp_dir) / 'encoded.mkv'
            with patch(
                'server.download_worker._run_ffmpeg',
                new=AsyncMock(side_effect=fake_encode),
            ) as run_ffmpeg, patch('server.download_worker.sys.stdout', StringIO()):
                outcome, message = await download_worker._encode_to_size_target(
                    config={
                        'video_codec': 'h264',
                        'video_crf': 22,
                        'max_crf': 30,
                        'max_encode_attempts': 2,
                    },
                    ctx={'output_duration': 3600, 'ref_size': 1000},
                    make_cmd=lambda _crf: ['ffmpeg'],
                    windows=[],
                    out_path=out_path,
                    total_frames=1000,
                )

        self.assertEqual(outcome, 'accepted')
        self.assertIn('within the 111% configured size allowance', message)
        run_ffmpeg.assert_awaited_once()

    async def test_live_abort_cutoff_grows_with_elapsed_encode_time(self):
        class FakeProgressBar:
            def __init__(self, total, **_kwargs):
                self.total = total
                self.n = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def update(self, amount):
                self.n += amount

            def set_postfix_str(self, *_args, **_kwargs):
                pass

        async def fake_stream(_cmd, on_progress):
            aborted = on_progress({'frame': '300', 'total_size': '375'})
            return 0, '', aborted

        with patch(
            'server.download_worker._run_ffmpeg_stream',
            new=AsyncMock(side_effect=fake_stream),
        ), patch('server.download_worker.tqdm', FakeProgressBar), patch(
            'server.download_worker.time.monotonic',
            side_effect=[0, 7200, 7201],
        ), patch('server.download_worker.sys.stdout', StringIO()):
            stats = await download_worker._run_ffmpeg(
                ['ffmpeg'],
                duration=1000,
                total_frames=1000,
                abort_above=1150,
                size_tolerance=(0.0, 0.03, 0.20),
            )

        self.assertFalse(stats['aborted'])
        self.assertEqual(stats['projected'], 1250)

    async def test_ytdlp_progress_updates_one_terminal_line(self):
        class OutputStream:
            def __init__(self):
                self.lines = iter((b'[download] 1%\r', b'[download] 2%\r', b''))

            async def read(self, _size):
                return next(self.lines)

        process = MagicMock(
            stdout=OutputStream(),
            returncode=0,
            wait=AsyncMock(),
        )
        output = StringIO()
        with patch(
            'server.download_worker.asyncio.create_subprocess_exec',
            new=AsyncMock(return_value=process),
        ), patch('server.download_worker.sys.stdout', output):
            await download_worker._run_ytdlp(['yt-dlp'], {'progress': True})

        self.assertEqual(output.getvalue().count('\n'), 1)

    async def test_ytdlp_reports_when_output_is_idle(self):
        class OutputStream:
            async def read(self, _size):
                await asyncio.sleep(0.01)
                return b""

        process = MagicMock(
            stdout=OutputStream(),
            returncode=0,
            wait=AsyncMock(),
        )
        output = StringIO()
        with patch(
            "server.download_worker.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ), patch(
            "server.download_worker.YTDLP_IDLE_STATUS_SECONDS",
            0.001,
        ), patch("server.download_worker.sys.stdout", output):
            await download_worker._run_ytdlp(["yt-dlp"], {"progress": True})

        self.assertIn("[YT-DLP] Still running", output.getvalue())

    async def test_video_resolution_uses_ffprobe(self):
        process = MagicMock(returncode=0)
        process.communicate = AsyncMock(
            return_value=(b'{"streams": [{"width": 1920, "height": 1080}]}', b'')
        )

        with patch(
            'server.download_worker.asyncio.create_subprocess_exec',
            new=AsyncMock(return_value=process),
        ) as create_process:
            resolution = await download_worker._get_video_resolution(
                pathlib.Path('video.mkv'),
                pathlib.Path('ffprobe.exe'),
            )

        self.assertEqual(resolution, '1920x1080')
        self.assertEqual(create_process.call_args.args[0], 'ffprobe.exe')

    def test_format_selector_prefers_original_audio_track(self):
        selector = download_worker._build_format_selector({
            'max_resolution': 1080,
            'p_vcodec': 'avc1',
            'p_acodec': 'mp4a',
        })

        self.assertIn('[language_preference>=10]', selector)
        self.assertIn('ba[language_preference>=10]', selector)
        self.assertIn('[dynamic_range=?SDR]', selector)

    def test_format_selector_falls_back_to_available_audio(self):
        selector = download_worker._build_format_selector({
            'max_resolution': 1080,
            'p_vcodec': 'avc1',
            'p_acodec': 'mp4a',
        })

        self.assertIn('+ba', selector)
        self.assertIn('b[height<=1080][dynamic_range=?SDR]', selector)
        self.assertNotIn('b[height<=1080]+', selector)

    def test_final_encode_defaults_to_available_h264_encoder(self):
        video_args, pixel_format = download_worker._video_codec_args({})

        self.assertIn('libx264', video_args)
        self.assertEqual(pixel_format, 'yuv420p')

    def test_final_encode_allows_explicit_av1(self):
        video_args, pixel_format = download_worker._video_codec_args({'video_codec': 'av1'})

        self.assertIn('libsvtav1', video_args)
        self.assertEqual(pixel_format, 'yuv420p10le')

    def test_final_encode_allows_configured_eight_bit_pixel_format(self):
        for codec in ('av1', 'hevc', 'h264'):
            with self.subTest(codec=codec):
                _, pixel_format = download_worker._video_codec_args({
                    'video_codec': codec,
                    'video_pixel_format': 'yuv420p',
                })

                self.assertEqual(pixel_format, 'yuv420p')

    def test_final_encode_rejects_unknown_pixel_format(self):
        with self.assertRaisesRegex(ValueError, 'video_pixel_format'):
            download_worker._video_codec_args({'video_pixel_format': 'rgb24'})

    def test_source_frame_rate_rejects_invalid_encoder_rate(self):
        self.assertEqual(
            download_worker._source_frame_rate({'r_frame_rate': '30/1'}),
            '30',
        )
        self.assertIsNone(
            download_worker._source_frame_rate({'r_frame_rate': '1000/1'}),
        )

    def test_max_video_fps_caps_source_rate_without_slowing_video(self):
        self.assertEqual(
            download_worker._resolve_frame_rate(
                {'r_frame_rate': '60/1'},
                {'max_video_fps': 29.97},
            ),
            '29.97',
        )
        self.assertEqual(
            download_worker._resolve_frame_rate(
                {'r_frame_rate': '24/1'},
                {'max_video_fps': 29.97},
            ),
            '24',
        )
        self.assertEqual(
            download_worker._resolve_frame_rate(
                {'r_frame_rate': '60/1'},
                {'max_video_fps': 0},
            ),
            '60',
        )

    def test_invalid_max_video_fps_falls_back_to_source_rate(self):
        with patch('server.download_worker.tout') as log:
            frame_rate = download_worker._resolve_frame_rate(
                {'r_frame_rate': '60/1'},
                {'max_video_fps': 'invalid'},
            )

        self.assertEqual(frame_rate, '60')
        log.assert_called_once_with(
            download_worker.MARKER_ENCODE,
            'max_video_fps (0) is not positive; using source frame rate (60).',
        )

    def test_video_frame_count_uses_ffprobe_frame_fields(self):
        self.assertEqual(
            download_worker._video_frame_count({'nb_frames': '120'}),
            120,
        )
        self.assertEqual(
            download_worker._video_frame_count({'nb_frames': 'N/A', 'nb_read_frames': '90'}),
            90,
        )
        self.assertIsNone(download_worker._video_frame_count({'nb_frames': 'N/A'}))

    def test_filter_graph_normalizes_video_frame_rate(self):
        graph = download_worker._build_filter_graph(
            [(0.0, 3.0)],
            0,
            'yuv420p10le',
            frame_rate='30',
        )

        self.assertIn('[vc]fps=30,format=yuv420p10le[v]', graph)

    def test_ffmpeg_resource_args_allow_automatic_threading(self):
        self.assertEqual(
            download_worker._ffmpeg_resource_args({'ffmpeg_threads': 0}),
            ['-threads', '0', '-filter_threads', '0', '-filter_complex_threads', '0'],
        )

    def test_ffmpeg_progress_accepts_numeric_timestamps(self):
        self.assertAlmostEqual(
            download_worker._progress_elapsed(
                {'out_time_us': '1500000'},
                10.0,
            ),
            1.5,
        )
        self.assertAlmostEqual(
            download_worker._progress_elapsed(
                {'out_time_ms': '2500000'},
                10.0,
            ),
            2.5,
        )
        self.assertAlmostEqual(
            download_worker._progress_elapsed(
                {'out_time': '00:00:03.250000'},
                10.0,
            ),
            3.25,
        )

    async def test_download_delegates_after_database_claim(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            class FakeDatabase:
                def get_status(self, url):
                    return None

                def is_done(self, url):
                    return False

                def claim(self, url):
                    return True

                def update_status(self, url, status):
                    pass

            with patch('server.download_worker.db.Database', return_value=FakeDatabase()), \
                    patch('server.download_worker._fetch_video_title_async', return_value='Example'), \
                    patch('server.download_worker._download_async', new=AsyncMock()) as download:
                with patch.dict(
                    download_worker.config_module.CONFIG,
                    {
                        'output_template': str(pathlib.Path(tmp_dir) / '%(title)s.%(ext)s'),
                        'recode_video': True,
                    },
                    clear=False,
                ):
                    download.return_value = {
                        'status': 'downloaded',
                        'saved_bytes': 0,
                    }
                    result = await download_worker.download_video(
                        'https://www.youtube.com/watch?v=dyKgT7EOpKU'
                    )

            self.assertEqual(result['status'], 'downloaded')
            download.assert_awaited_once()

    async def test_download_retries_when_database_says_downloaded_but_file_is_missing(self):
        class FakeDatabase:
            def get_status(self, url):
                return 'downloaded'

            def is_done(self, url):
                return False

            def claim(self, url):
                return True

            def update_status(self, url, status):
                pass

        with patch('server.download_worker.db.Database', return_value=FakeDatabase()), \
                patch('server.download_worker._fetch_video_title_async', return_value='Missing'), \
                patch('server.download_worker._download_async', new=AsyncMock()) as download:
            with patch.dict(
                download_worker.config_module.CONFIG,
                {
                    'output_template': 'missing-downloads/%(title)s.%(ext)s',
                    'recode_video': True,
                },
                clear=False,
            ):
                await download_worker.download_video(
                    'https://www.youtube.com/watch?v=dyKgT7EOpKU'
                )

        download.assert_awaited_once()

    async def test_download_skips_unset_ffmpeg_env_path(self):
        config = {
            'output_template': 'downloads/%(title)s.%(ext)s',
            'ffmpeg_loc': '.env/FFMPEG',
            'preferred_video_container': ['mp4'],
            'p_vcodec': 'avc1',
            'p_acodec': 'mp4a',
            'write_subtitles': True,
            'subtitle_languages': ['en', 'de'],
        }
        with patch.dict(os.environ, {}):
            if 'FFMPEG' in os.environ:
                del os.environ['FFMPEG']

            args = download_worker._build_download_args(
                'https://www.youtube.com/watch?v=dyKgT7EOpKU',
                'Example',
                config,
                [],
                None,
                pathlib.Path('downloads/%(title)s.%(ext)s'),
                'paths.txt',
            )

        self.assertNotIn('--ffmpeg-location', args)
        self.assertIn('--no-playlist', args)
        self.assertIn('--windows-filenames', args)
        self.assertIn('--force-overwrites', args)
        self.assertIn('--file-access-retries', args)
        self.assertIn('--write-subs', args)
        self.assertIn('--sub-langs', args)
        self.assertIn('en,de', args)
        self.assertNotIn('--write-auto-subs', args)

class TestShutdownOnIdle(unittest.TestCase):
    def test_shutdown_option_requires_positive_minutes(self):
        import app_nano

        with self.assertRaises(SystemExit):
            app_nano._parse_args(['--shutdown_on_idle', '0'])

    def test_shutdown_option_is_parsed(self):
        import app_nano

        args = app_nano._parse_args(['--shutdown_on_idle', '15'])
        self.assertEqual(args.shutdown_on_idle, 15)


if __name__ == '__main__':
    unittest.main()