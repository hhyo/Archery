// Event-sequence tests for common/static/sqlquery/mq_query.js.
// Run: node sql/tests/js/mq_query_scenarios.js  (also run by sql/tests/test_mq_query_js.py)
'use strict';

const assert = require('assert');
const path = require('path');

const Mq = require(path.join(__dirname, '..', '..', '..', 'common', 'static', 'sqlquery', 'mq_query.js'));

const TARGET = {instance_name: 'mqtt_ins', db_name: 'default'};
const COLS = ['topic', 'payload', 'qos', 'retain'];
const row = (payload) => ['demo', payload, 0, false];

function makeEnv() {
    const env = {
        now: 0,
        timers: [],
        timerSeq: 0,
        creates: [],
        gets: [],
        cancels: [],
        syncs: [],
        alerts: [],
        modes: [],
        renders: [],
        tabs: {},
        tabSeq: 0,
    };
    const deps = {
        createJob(target, line, ok, fail) {
            env.creates.push({target, line, ok, fail});
        },
        getJob(jobId, since, ok, fail) {
            env.gets.push({jobId, since, ok, fail, at: env.now, answered: false});
        },
        cancelJob(jobId, keepalive) {
            env.cancels.push({jobId, keepalive});
        },
        runSync(line, target, done) {
            env.syncs.push({line, done});
        },
        openJobTab(jobId) {
            env.tabSeq += 1;
            const tabN = String(env.tabSeq);
            env.tabs[tabN] = jobId;
            return tabN;
        },
        ownsTab(jobId, tabN) {
            return env.tabs[tabN] === jobId;
        },
        render(tabN, view) {
            env.renders.push({tabN, view: JSON.parse(JSON.stringify(view))});
        },
        setMode(mode) {
            env.modes.push(mode);
        },
        alert(msg) {
            env.alerts.push(msg);
        },
        setTimeout(fn, ms) {
            env.timerSeq += 1;
            env.timers.push({id: env.timerSeq, at: env.now + ms, fn});
            return env.timerSeq;
        },
        clearTimeout(id) {
            env.timers = env.timers.filter((t) => t.id !== id);
        },
    };
    env.ctl = Mq.createController(deps);
    env.mode = () => env.modes[env.modes.length - 1];
    env.lastRender = () => env.renders[env.renders.length - 1];
    env.advance = (ms) => {
        const until = env.now + ms;
        for (;;) {
            env.timers.sort((a, b) => a.at - b.at);
            const t = env.timers[0];
            if (!t || t.at > until) {
                break;
            }
            env.timers.shift();
            env.now = t.at;
            t.fn();
        }
        env.now = until;
    };
    env.openGet = () => env.gets.find((g) => !g.answered);
    env.openGets = () => env.gets.filter((g) => !g.answered);
    env.answer = (job) => {
        const g = env.openGet();
        assert.ok(g, 'expected an outstanding GET');
        g.answered = true;
        g.ok(Object.assign({row_offset: g.since, rows: [], column_list: COLS}, job));
        return g;
    };
    env.answerError = (status) => {
        const g = env.openGet();
        assert.ok(g, 'expected an outstanding GET');
        g.answered = true;
        g.fail(status);
        return g;
    };
    // Submit one sub and let its create succeed; returns the job id.
    env.startSub = (jobId = 'job1', lines = ['sub -t demo -C 5']) => {
        assert.strictEqual(env.ctl.runBatch(lines, 'mqtt', TARGET), true);
        const create = env.creates[env.creates.length - 1];
        create.ok({job_id: jobId});
        env.advance(0);
        return jobId;
    };
    return env;
}

const scenarios = {
    'routing: only mqtt sub is async, connection flags and quotes are skipped'() {
        assert.strictEqual(Mq.isAsyncLine('sub -t demo', 'mqtt'), true);
        assert.strictEqual(Mq.isAsyncLine('mqttx -h 127.0.0.1 -p 1883 sub -t demo -C 1', 'mqtt'), true);
        assert.strictEqual(Mq.isAsyncLine('mqttx -P "two words" sub -t demo', 'mqtt'), true);
        assert.strictEqual(Mq.isAsyncLine('mqttx -P "" sub -t demo', 'mqtt'), true);
        assert.strictEqual(Mq.isAsyncLine("mqttx --password='' sub -t demo", 'mqtt'), true);
        assert.strictEqual(Mq.isAsyncLine('pub -t demo -m hi', 'mqtt'), false);
        assert.strictEqual(Mq.isAsyncLine('get queue=q', 'rabbitmq'), false);
        assert.strictEqual(Mq.isAsyncLine('sub -t demo', 'rabbitmq'), false);
        assert.deepStrictEqual(Mq.splitShellWords('a "" b'), ['a', '', 'b']);
        assert.deepStrictEqual(Mq.splitEditorLines('# c\n\n sub -t a \r\nhelp'), ['sub -t a', 'help']);
    },

    'two subs in one submit are refused before anything is created'() {
        const env = makeEnv();
        assert.strictEqual(env.ctl.runBatch(['sub -t a', 'help', 'sub -t b'], 'mqtt', TARGET), false);
        assert.deepStrictEqual(env.alerts, [Mq.ONE_SUB_MSG]);
        assert.strictEqual(env.creates.length, 0);
        assert.strictEqual(env.mode(), 'idle');
    },

    'a new submit while a subscription runs is refused and Stop stays'() {
        const env = makeEnv();
        env.startSub();
        assert.strictEqual(env.mode(), 'subscribed');
        assert.strictEqual(env.ctl.runBatch(['sub -t other'], 'mqtt', TARGET), false);
        assert.strictEqual(env.ctl.refuseIfActive(), true);
        assert.deepStrictEqual(env.alerts, [Mq.BUSY_MSG, Mq.BUSY_MSG]);
        assert.strictEqual(env.creates.length, 1);
        assert.strictEqual(env.mode(), 'subscribed');
    },

    'polls with a cursor, appends only new rows and skips unchanged renders'() {
        const env = makeEnv();
        env.startSub();
        assert.strictEqual(env.answer({status: 'partial', row_count: 1, rows: [row('a')]}).since, 0);
        env.advance(Mq.POLL_INTERVAL_MS);
        assert.strictEqual(env.answer({status: 'partial', row_offset: 1, row_count: 2, rows: [row('b')]}).since, 1);
        const renders = env.renders.length;
        env.advance(Mq.POLL_INTERVAL_MS);
        assert.strictEqual(env.answer({status: 'partial', row_offset: 2, row_count: 2}).since, 2);
        assert.strictEqual(env.renders.length, renders, 'unchanged poll must not re-render');
        env.advance(Mq.POLL_INTERVAL_MS);
        env.answer({status: 'done', row_offset: 2, row_count: 2});
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a'), row('b')]);
        assert.strictEqual(env.lastRender().view.status, 'done');
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.timers.length, 0);
    },

    'a response that overlaps rows already held does not duplicate them'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.advance(Mq.POLL_INTERVAL_MS);
        env.answer({status: 'partial', row_offset: 0, row_count: 2, rows: [row('a'), row('b')]});
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a'), row('b')]);
    },

    'stop during create cancels the late job and shows nothing'() {
        const env = makeEnv();
        env.ctl.runBatch(['sub -t demo', 'help'], 'mqtt', TARGET);
        assert.strictEqual(env.mode(), 'busy');
        env.ctl.stop();
        env.creates[0].ok({job_id: 'late'});
        assert.deepStrictEqual(env.cancels, [{jobId: 'late', keepalive: false}]);
        assert.deepStrictEqual(env.tabs, {});
        assert.strictEqual(env.syncs.length, 0, 'remaining lines must not run');
        assert.strictEqual(env.mode(), 'idle');
        env.advance(60000);
        assert.strictEqual(env.gets.length, 0);
    },

    'stop keeps the same poll loop until the final status and keeps rows'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.ctl.stop();
        assert.deepStrictEqual(env.cancels, [{jobId: 'job1', keepalive: false}]);
        assert.strictEqual(env.mode(), 'stopping');
        env.advance(0);
        env.answer({status: 'partial', row_offset: 1, row_count: 1});
        assert.strictEqual(env.mode(), 'stopping');
        env.advance(Mq.POLL_INTERVAL_MS);
        env.answer({status: 'cancelled', row_offset: 1, row_count: 1});
        assert.strictEqual(env.lastRender().view.status, 'cancelled');
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.timers.length, 0);
        // Resent once per unfinished poll in case the first request failed.
        assert.deepStrictEqual(env.cancels.map((c) => c.jobId), ['job1', 'job1']);
    },

    '403 ends the job instead of polling forever'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.advance(Mq.POLL_INTERVAL_MS);
        env.answerError(403);
        assert.strictEqual(env.lastRender().view.error, Mq.NO_ACCESS_MSG);
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.timers.length, 0);
    },

    'stop gives up after the poll cap without claiming the server cancelled'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.ctl.stop();
        for (let i = 0; i < 100 && env.mode() === 'stopping'; i++) {
            env.advance(Mq.POLL_INTERVAL_MS);
            if (env.openGet()) {
                env.answer({status: 'running', row_offset: 1, row_count: 1});
            }
        }
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.lastRender().view.status, 'running');
        assert.strictEqual(env.lastRender().view.warning, Mq.STOP_UNCONFIRMED_MSG);
        assert.notStrictEqual(env.lastRender().view.status, 'cancelled');
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.ok(env.gets.length <= 1 + Mq.MAX_POLLS_AFTER_STOP + 1, `gets=${env.gets.length}`);
    },

    'stop poll failures do not claim the server cancelled'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.ctl.stop();
        for (let i = 0; i < 100 && env.mode() === 'stopping'; i++) {
            env.advance(Mq.POLL_INTERVAL_MS);
            if (env.openGet()) {
                env.answerError(500);
            }
        }
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.lastRender().view.status, 'partial');
        assert.strictEqual(env.lastRender().view.warning, Mq.STOP_UNCONFIRMED_MSG);
        assert.notStrictEqual(env.lastRender().view.status, 'cancelled');
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.ok(env.gets.length <= 1 + Mq.MAX_POLLS_AFTER_STOP + 1, `gets=${env.gets.length}`);
    },

    'only one GET is in flight, even when Stop is clicked during a poll'() {
        const env = makeEnv();
        env.startSub();
        assert.strictEqual(env.openGets().length, 1);
        env.ctl.stop();
        env.advance(5000);
        assert.strictEqual(env.openGets().length, 1);
        env.answer({status: 'cancelled', row_count: 0});
        assert.strictEqual(env.mode(), 'idle');
    },

    'request rate stays at one GET per interval for a long subscription'() {
        const env = makeEnv();
        env.startSub();
        for (let t = 0; t < 60000; t += 100) {
            if (env.openGet()) {
                env.answer({status: 'running', row_count: 0});
            }
            env.advance(100);
        }
        assert.ok(env.gets.length <= 61, `gets=${env.gets.length}`);
    },

    '429 backs off before the next poll'() {
        const env = makeEnv();
        env.startSub();
        const first = env.answerError(429);
        env.advance(Mq.THROTTLED_RETRY_MS - 1);
        assert.strictEqual(env.gets.length, 1);
        env.advance(1);
        assert.strictEqual(env.gets.length, 2);
        assert.ok(env.gets[1].at - first.at >= Mq.THROTTLED_RETRY_MS);
    },

    '404 ends the job and keeps the rows already received'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.advance(Mq.POLL_INTERVAL_MS);
        env.answerError(404);
        assert.strictEqual(env.lastRender().view.status, 'failed');
        assert.strictEqual(env.lastRender().view.error, Mq.LOST_JOB_MSG);
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.strictEqual(env.mode(), 'idle');
        assert.strictEqual(env.timers.length, 0);
    },

    'other poll errors retry instead of ending the job'() {
        const env = makeEnv();
        env.startSub();
        env.answerError(500);
        env.advance(Mq.POLL_INTERVAL_MS);
        assert.strictEqual(env.openGets().length, 1);
        assert.strictEqual(env.mode(), 'subscribed');
    },

    'failed job keeps rows and reports the error'() {
        const env = makeEnv();
        env.startSub();
        env.answer({status: 'failed', error: 'connection lost', row_count: 1, rows: [row('a')]});
        assert.strictEqual(env.lastRender().view.error, 'connection lost');
        assert.deepStrictEqual(env.lastRender().view.rows, [row('a')]);
        assert.strictEqual(env.mode(), 'idle');
    },

    'closing the job tab cancels it and ignores the in-flight poll'() {
        const env = makeEnv();
        env.startSub();
        const renders = env.renders.length;
        delete env.tabs['1'];
        env.ctl.onTabClosed('job1');
        assert.deepStrictEqual(env.cancels, [{jobId: 'job1', keepalive: false}]);
        assert.strictEqual(env.mode(), 'idle');
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        env.advance(60000);
        assert.strictEqual(env.renders.length, renders);
        assert.strictEqual(env.gets.length, 1);
    },

    'a tab that no longer belongs to the job never receives its rows'() {
        const env = makeEnv();
        env.startSub();
        const renders = env.renders.length;
        env.tabs['1'] = 'someone-else';
        env.answer({status: 'partial', row_count: 1, rows: [row('a')]});
        assert.strictEqual(env.renders.length, renders);
        assert.deepStrictEqual(env.cancels, [{jobId: 'job1', keepalive: false}]);
        assert.strictEqual(env.mode(), 'idle');
    },

    'page leave cancels with keepalive and blocks late creates'() {
        const env = makeEnv();
        env.startSub();
        env.ctl.onPageLeave();
        assert.deepStrictEqual(env.cancels, [{jobId: 'job1', keepalive: true}]);
        assert.strictEqual(env.timers.length, 0);
        assert.strictEqual(env.mode(), 'idle', 'a page restored from bfcache must not show Stop');

        const env2 = makeEnv();
        env2.ctl.runBatch(['sub -t demo'], 'mqtt', TARGET);
        env2.ctl.onPageLeave();
        env2.creates[0].ok({job_id: 'late'});
        assert.deepStrictEqual(env2.cancels, [{jobId: 'late', keepalive: false}]);
        assert.strictEqual(env2.gets.length, 0);
    },

    'sync lines after the sub keep running while the button stays Stop'() {
        const env = makeEnv();
        env.startSub('job1', ['sub -t demo', 'help']);
        assert.strictEqual(env.syncs.length, 1);
        assert.strictEqual(env.mode(), 'subscribed');
        env.syncs[0].done();
        assert.strictEqual(env.mode(), 'subscribed');
        env.answer({status: 'done', row_count: 0});
        assert.strictEqual(env.mode(), 'idle');
    },

    'Ctrl-Enter during stop cleanup is refused and the page stays stopping'() {
        const env = makeEnv();
        env.startSub();
        env.ctl.stop();
        assert.strictEqual(env.ctl.refuseIfActive(), true);
        assert.strictEqual(env.mode(), 'stopping');
        assert.strictEqual(env.creates.length, 1);
    },

    'a failed create reports once and the batch continues'() {
        const env = makeEnv();
        env.ctl.runBatch(['sub -t demo', 'help'], 'mqtt', TARGET);
        env.creates[0].fail('无权访问该查询任务');
        assert.deepStrictEqual(env.alerts, ['无权访问该查询任务']);
        assert.strictEqual(env.syncs.length, 1);
        env.syncs[0].done();
        assert.strictEqual(env.mode(), 'idle');
    },

    'a new subscription can start after the previous one finished'() {
        const env = makeEnv();
        env.startSub('job1');
        env.answer({status: 'done', row_count: 0});
        env.startSub('job2');
        assert.strictEqual(env.mode(), 'subscribed');
        assert.strictEqual(env.openGet().jobId, 'job2');
    },
};

const results = [];
for (const [name, fn] of Object.entries(scenarios)) {
    try {
        fn();
        results.push({name, ok: true});
    } catch (err) {
        results.push({name, ok: false, error: String(err && err.stack || err)});
    }
}
process.stdout.write(JSON.stringify(results));
process.exitCode = results.every((r) => r.ok) ? 0 : 1;
