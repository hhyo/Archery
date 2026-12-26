/*
 * 查询页表名下拉框的数据。
 *
 * 库里有几万张表时，为每张表都建选项会让浏览器卡住。完整表名保存在数组里，
 * 下拉框最多放 limit 个；搜索时查完整数组。DOM 操作由 sqlquery.html 提供。
 */
(function (root, factory) {
    var api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    } else {
        root.ArcheryTableList = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    function createTableList(limit) {
        var names = [];
        return {
            set: function (list) { names = list || []; },
            has: function (name) { return names.indexOf(name) !== -1; },
            isLarge: function () { return names.length > limit; },
            // 返回要显示的表名。current 是已选中的表，始终保留，否则重建选项后会丢失选择
            pick: function (query, current) {
                var q = String(query || '').toUpperCase();
                var shown = [];
                var truncated = false;
                for (var i = 0; i < names.length; i++) {
                    if (q && String(names[i]).toUpperCase().indexOf(q) === -1) {
                        continue;
                    }
                    if (shown.length === limit) {
                        truncated = true;
                        break;
                    }
                    shown.push(names[i]);
                }
                if (current && shown.indexOf(current) === -1 && names.indexOf(current) !== -1) {
                    shown.unshift(current);
                }
                return {names: shown, truncated: truncated};
            }
        };
    }

    return {createTableList: createTableList};
});
