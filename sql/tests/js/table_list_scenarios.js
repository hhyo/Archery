// Tests for common/static/sqlquery/table_list.js.
// Run: node sql/tests/js/table_list_scenarios.js  (also run by sql/tests/test_table_list_js.py)
'use strict';

const assert = require('assert');
const path = require('path');

const {createTableList} = require(path.join(__dirname, '..', '..', '..', 'common', 'static', 'sqlquery', 'table_list.js'));

const many = Array.from({length: 90000}, (_, i) => `Biz_${String(i).padStart(5, '0')}`);
const listOf = (names, limit = 1000) => {
    const list = createTableList(limit);
    list.set(names);
    return list;
};

const scenarios = {
    'a normal list is shown in full'() {
        const list = listOf(['b', 'a', 'c'], 3);
        assert.strictEqual(list.isLarge(), false);
        assert.deepStrictEqual(list.pick(''), {names: ['b', 'a', 'c'], truncated: false});
    },
    'a large list shows the first tables'() {
        const list = listOf(many);
        assert.strictEqual(list.isLarge(), true);
        assert.deepStrictEqual(list.pick(''), {names: many.slice(0, 1000), truncated: true});
    },
    'search covers every table and ignores case'() {
        assert.deepStrictEqual(listOf(many).pick('biz_89999'), {names: ['Biz_89999'], truncated: false});
        assert.deepStrictEqual(listOf(many).pick('missing'), {names: [], truncated: false});
    },
    'a broad search is limited too'() {
        const picked = listOf(many).pick('9');
        assert.strictEqual(picked.names.length, 1000);
        assert.strictEqual(picked.truncated, true);
    },
    'exactly limit matches are not reported as truncated'() {
        assert.strictEqual(listOf(many.slice(0, 1000)).pick('').truncated, false);
    },
    'the selected table is kept'() {
        assert.strictEqual(listOf(many).pick('', 'Biz_89999').names[0], 'Biz_89999');
        assert.deepStrictEqual(listOf(many).pick('00001', 'Biz_00001').names, ['Biz_00001']);
        assert.deepStrictEqual(listOf(many).pick('00001', 'is-empty').names, ['Biz_00001']);
    },
    'tables of the previous database are forgotten'() {
        const list = listOf(many);
        list.set([]);
        assert.strictEqual(list.has('Biz_00001'), false);
        assert.deepStrictEqual(list.pick(''), {names: [], truncated: false});
    },
};

const results = Object.entries(scenarios).map(([name, run]) => {
    try {
        run();
        return {name, ok: true};
    } catch (error) {
        return {name, ok: false, error: String(error && error.stack)};
    }
});
console.log(JSON.stringify(results));
