"""Offline stdio double shaped like the captured 0.170.0 RPC frames."""
import json
import sys


THREAD = 'fake-thread'
TURN = 'fake-turn'
EXEC_ONLY = ('--ignore-user-config', '--json', '-o', '--output-schema',
             '--skip-git-repo-check', '-C', '-s', '-m')
APP_USAGE = 'Usage: codex app-server --strict-config --listen <URL> --config <key=value> --disable <FEATURE>'


def unexpected_argument(arg):
    print(f"error: unexpected argument '{arg}' found\n"
          "  tip: 'app-server --print-startup-config' exists\n"
          'Usage: codex [OPTIONS] [PROMPT]\n'
          '       codex [OPTIONS] <COMMAND> [ARGS]', file=sys.stderr)


def app_options(argv):
    args = iter(argv)
    app = False
    startup = False
    transport = None
    for arg in args:
        if arg == 'app-server' and not app:
            app = True
        elif arg in ('-c', '--config', '--enable', '--disable'):
            if next(args, None) is None:
                return False
        elif app and arg == '--listen':
            if next(args, None) is None:
                return False
            transport = '--listen <URL>'
        elif app and (arg == '--stdio' or arg.startswith('--listen=')):
            transport = '--stdio' if arg == '--stdio' else '--listen <URL>'
        elif app and arg == '--print-startup-config':
            startup = True
        elif app and arg == '--strict-config':
            continue
        else:
            unexpected_argument(arg)
            return False
    if startup and transport:
        print(f"error: the argument '{transport}' cannot be used with '--print-startup-config'\n"
              f'{APP_USAGE}', file=sys.stderr)
        return False
    return app


def emit(**frame):
    print(json.dumps(frame), flush=True)


def item_events(turn=TURN):
    command = dict(type='commandExecution', id='exec-fixture', command='/bin/sleep 1',
                   status='inProgress', aggregatedOutput=None, exitCode=None)
    emit(method='item/started', params=dict(threadId=THREAD, turnId=turn, item=command))
    emit(method='item/completed', params=dict(threadId=THREAD, turnId=turn,
         item=dict(command, status='completed', aggregatedOutput='fixture output', exitCode=0)))
    emit(method='item/completed', params=dict(threadId=THREAD, turnId=turn,
         item=dict(type='agentMessage', id='msg-fixture', text='가짜 메시지', phase='commentary')))


def report():
    return dict(schema_version=2, status='completed', summary='가짜 앱 서버 완료',
                criteria_results=[dict(criterion='C1', met=True, evidence='가짜 보고')],
                blocking_questions=[], observations=[], remaining_work=[], blockers=[],
                extension_request=None, findings=[], files_read=[], files_changed=[],
                checks=[], sources=[], uncertainties=[])


def complete(text, turn_id=TURN):
    # Include commentary after the final item to catch selection by item position.
    items = [dict(type='agentMessage', phase='commentary', text='보고가 아닌 메시지')]
    if text is not None:
        items.insert(0, dict(type='agentMessage', phase='final_answer', text=text))
    emit(method='turn/completed', params=dict(threadId=THREAD,
         turn=dict(id=turn_id, rootTurnId=turn_id, status='completed', itemsView='summary',
                   error=None, items=items)))


def main():
    scenario, *argv = sys.argv[1:]
    if argv == ['--version']:
        print('codex-cli 0.170.0')
        return
    if not app_options(argv):
        return 2
    assert '--strict-config' in argv
    assert 'default_permissions="harness"' in argv
    if '--print-startup-config' in argv:
        if scenario == 'probe-error':
            unexpected_argument('--ignore-user-config')
            return 2
        emit(appServerVersion='0.170.0', configRequirements=dict(supportsIndependentSpeedModes=True, requirements=None))
        return
    if scenario == 'startup-error':
        unexpected_argument('--ignore-user-config')
        print('config line with private value', file=sys.stderr)
        return 2
    opened = False
    for line in sys.stdin:
        frame = json.loads(line)
        method, rid, params = frame['method'], frame.get('id'), frame.get('params', {})
        if method == 'initialize':
            assert params['clientInfo']['name'] == 'codex-harness'
            emit(id=rid, result=dict(userAgent='fake/0.170.0', platformFamily='unix'))
        elif method == 'initialized':
            opened = True
        elif method in ('thread/start', 'thread/resume'):
            assert opened and params['approvalPolicy'] == 'never'
            assert params['cwd'] and params['model']
            assert 'sandbox' not in params
            assert 'write_scope' in params['developerInstructions']
            assert (method == 'thread/resume') == (scenario == 'resume')
            if method == 'thread/resume':
                assert params['threadId'] == THREAD
            emit(id=rid, result=dict(thread=dict(id=THREAD, turns=[])))
        elif method == 'turn/start':
            assert params['threadId'] == THREAD
            assert params['outputSchema']['properties']['status']
            assert params['input'][0]['type'] == 'text'
            if scenario == 'eof':
                return
            if scenario == 'broken':
                print('{bad frame', flush=True)
                return
            reply = dict(id=rid, result=dict(turn=dict(id=TURN, items=[], status='inProgress')))
            final_text = json.dumps(report()) if scenario != 'bad-report' else '{"status":"completed"}'
            if scenario == 'early-complete':
                item_events('other-turn')
                item_events()
                complete(final_text)
            emit(**reply)
            if scenario in ('complete', 'resume', 'bad-report'):
                if scenario == 'complete':
                    item_events()
                complete(final_text)
            if scenario == 'other-turn':
                complete(final_text, 'other-turn')
                return
            if scenario == 'no-final':
                complete(None)
        elif method == 'turn/steer':
            assert params['threadId'] == THREAD and params['expectedTurnId'] == TURN
            assert params['clientUserMessageId']
            assert params['input'][0]['type'] == 'text'
            if scenario == 'reject':
                emit(id=rid, error=dict(code=-32600, message='expected active turn id fake-turn but found another-turn'))
            elif scenario == 'accept':
                emit(id=rid, result=dict(turnId=TURN))
            elif scenario != 'drop':
                raise AssertionError('unexpected steer')
            complete(json.dumps(report()))
        else:
            raise AssertionError(method)


if __name__ == '__main__':
    sys.exit(main())
