# -*- coding:utf-8 -*-
import logging
import math

import sqlparse
from django.forms import model_to_dict
from sqlparse.lexer import tokenize
from sqlparse.tokens import Comment, Keyword, Whitespace
import pandas as pd

from sql.engines.goinception import GoInceptionEngine
from sql.models import DataMaskingRules, DataMaskingColumns
import re
import traceback

logger = logging.getLogger("default")


def data_masking(instance, db_name, sql, sql_result):
    """脱敏数据"""
    try:
        keywords_count = {}
        # 解析查询语句，判断UNION需要单独处理
        p = sqlparse.parse(sql)[0]
        for token in p.tokens:
            if token.ttype is Keyword and token.value.upper() in ["UNION", "UNION ALL"]:
                keywords_count["UNION"] = keywords_count.get("UNION", 0) + 1
        if instance.db_type == "mongo":
            select_list = [
                {
                    "index": index,
                    "field": field,
                    "type": "varchar",
                    "table": "*",
                    "schema": db_name,
                    "alias": field,
                }
                for index, field in enumerate(sql_result.column_list)
            ]
        else:
            # 通过goInception获取select list
            inception_engine = GoInceptionEngine()
            select_list = inception_engine.query_data_masking(
                instance=instance, db_name=db_name, sql=sql
            )
        # 如果UNION存在，那么调用去重函数
        select_list = (
            del_repeat(select_list, keywords_count) if keywords_count else select_list
        )
        # 分析语法树获取命中脱敏规则的列数据
        hit_columns = analyze_query_tree(select_list, instance)
        sql_result.mask_rule_hit = True if hit_columns else False
        # 对命中规则列hit_columns的数据进行脱敏
        masking_rules = {
            i.rule_type: model_to_dict(i) for i in DataMaskingRules.objects.all()
        }
        if hit_columns and sql_result.rows:
            rows = list(sql_result.rows)
            for column in hit_columns:
                index, rule_type = column["index"], column["rule_type"]
                masking_rule = masking_rules.get(rule_type)
                # 如果是默认的三段式通用脱敏规则，数据库没有查询结果，则创建一个对象。
                if not masking_rule and rule_type == 100:
                    masking_rule_obj, created = DataMaskingRules.objects.get_or_create(
                        rule_type=100,
                        rule_regex="^([\\s\\S]{0,}?)([\\s\\S]{0,}?)([\\s\\S]{0,}?)$",
                        hide_group=2,
                        rule_desc="三段式通用脱敏规则：内部实现，正则暂不支持修改，隐藏组支持修改。",
                    )
                    if created:
                        masking_rule = model_to_dict(masking_rule_obj)
                        masking_rules[rule_type] = masking_rule  # 更新字典
                        masking_rule = masking_rules.get(rule_type)
                if not masking_rule:
                    continue
                for idx, item in enumerate(rows):
                    rows[idx] = list(item)
                    rows[idx][index] = regex(masking_rule, rows[idx][index])
                sql_result.rows = rows
            # 脱敏结果
            sql_result.is_masked = True
    except Exception as msg:
        logger.warning(f"数据脱敏异常，错误信息：{traceback.format_exc()}")
        sql_result.error = str(msg)
        sql_result.status = 1
    return sql_result


def del_repeat(select_list, keywords_count):
    """输入的 data 是inception_engine.query_data_masking的list结果
    去重前
    [{'index': 0, 'field': 'phone', 'type': 'varchar(80)', 'table': 'users', 'schema': 'db1', 'alias': 'phone'}, {'index': 1, 'field': 'phone', 'type': 'varchar(80)', 'table': 'users', 'schema': 'db1', 'alias': 'phone'}]
    去重后
    [{'index': 0, 'field': 'phone', 'type': 'varchar(80)', 'table': 'users', 'schema': 'db1', 'alias': 'phone'}]
    返回同样结构的list.
    keywords_count 关键词出现的次数
    """
    # 先将query_tree转换成表，方便统计
    df = pd.DataFrame(select_list)

    # 从原来的库、表、字段去重改为字段
    # result_index = df.groupby(['field', 'table', 'schema']).filter(lambda g: len(g) > 1).to_dict('records')
    result_index = df.groupby(["field"]).filter(lambda g: len(g) > 1).to_dict("records")

    # 再统计重复数量
    result_len = len(result_index)

    # 再计算取列表前多少的值=重复数量/(union次数+1)
    group_count = int(result_len / (keywords_count["UNION"] + 1))

    result = result_index[:group_count]
    return result


def analyze_query_tree(select_list, instance):
    """解析select list, 返回命中脱敏规则的列信息"""
    # 获取实例全部激活的脱敏字段信息，减少循环查询，提升效率
    masking_columns = {
        f"{i.instance}-{i.table_schema}-{i.table_name}-{i.column_name.lower()}": model_to_dict(
            i
        )
        for i in DataMaskingColumns.objects.filter(instance=instance, active=True)
    }
    # 遍历select_list 格式化命中的列信息
    hit_columns = []
    for column in select_list:
        table_schema, table, field = (
            column.get("schema"),
            column.get("table"),
            column.get("field"),
        )
        field = field.lower()
        masking_column = masking_columns.get(
            f"{instance}-{table_schema}-{table}-{field}"
        )

        # 未找到。看看通用的规则是否存在。
        if not masking_column:
            masking_column = masking_columns.get(f"{instance}-*-*-{field}")

        if masking_column:
            hit_columns.append(
                {
                    "instance_name": instance.instance_name,
                    "table_schema": table_schema,
                    "table_name": table,
                    "column_name": field,
                    "rule_type": masking_column["rule_type"],
                    "is_hit": True,
                    "index": column["index"],
                }
            )
    return hit_columns


def regex(masking_rule, value):
    """利用正则表达式脱敏数据"""
    # 如果为null或none或空字符串，则不脱敏直接返回。
    if not value:
        return value
    rule_regex = masking_rule["rule_regex"]

    rule_type = masking_rule["rule_type"]
    # 系统通用规则正则表达式。 这是动态的。
    if rule_type == 100 and isinstance(value, str):
        value_average = math.floor(len(value) / 3)
        value_remainder = len(value) % 3
        value_average_1 = str(value_average)
        value_average_2 = str(value_average + (1 if value_remainder > 0 else 0))
        value_average_3 = str(value_average + (1 if value_remainder > 1 else 0))
        # value_len_str=str(value_len if value_len >= 1 else 1)
        rule_regex = (
            "^([\\s\\S]{"
            + value_average_1
            + ",}?)([\\s\\S]{"
            + value_average_2
            + ",}?)([\\s\\S]{"
            + value_average_3
            + ",}?)$"
        )

    hide_group = masking_rule["hide_group"]
    # 正则匹配必须分组，隐藏的组会使用****代替
    try:
        p = re.compile(rule_regex, re.I)
        m = p.search(str(value))
        masking_str = ""
        if m is None:
            return value
        for i in range(m.lastindex):
            if i == hide_group - 1:
                # 长度不对外隐藏，还原长度。
                group = "*" * len(m.group(i + 1))
            else:
                group = m.group(i + 1)
            masking_str = masking_str + group
        return masking_str
    except AttributeError:
        return value


def brute_mask(instance, sql_result):
    """输入的是一个resultset
    sql_result.full_sql
    sql_result.rows 查询结果列表 List , list内的item为tuple

    返回同样结构的sql_result , error 中写入脱敏时产生的错误.
    """
    # 读取所有关联实例的脱敏规则，去重后应用到结果集，不会按照具体配置的字段匹配
    rule_types = (
        DataMaskingColumns.objects.filter(instance=instance)
        .values_list("rule_type", flat=True)
        .distinct()
    )
    masking_rules = DataMaskingRules.objects.filter(rule_type__in=rule_types)
    for reg in masking_rules:
        compiled_r = re.compile(reg.rule_regex, re.I)
        replace_pattern = r""
        rows = list(sql_result.rows)
        for i in range(1, compiled_r.groups + 1):
            if i == int(reg.hide_group):
                replace_pattern += r"****"
            else:
                replace_pattern += r"\{}".format(i)
        for i in range(len(sql_result.rows)):
            temp_value_list = []
            for j in range(len(sql_result.rows[i])):
                # 进行正则替换
                temp_value_list += [
                    compiled_r.sub(replace_pattern, str(sql_result.rows[i][j]))
                ]
            rows[i] = tuple(temp_value_list)
        sql_result.rows = rows
    return sql_result


def contains_union(sql):
    """判断 SQL 是否包含 UNION 组合查询, 字符串和带引号的标识符里的 union 不算"""
    # 1.0union 这样紧跟在数字后面的也是 UNION
    union = re.compile(r"\b(\d\w*)?union\b", re.I)
    if re.search(r"[\\#$\[]|--|/\*|\bn?q'", sql, re.I):
        # 含转义、注释等写法时, 各数据库对字符串边界的解释不同, 按原文判断, 宁可多拦截
        return bool(union.search(sql))
    return any(
        union.search(value)
        for _, value in tokenize(sql)
        if not value.startswith(("'", '"', "`"))
    )


def _skip_trivia(tokens, index):
    while index < len(tokens) and (
        tokens[index][0] in Whitespace or tokens[index][0] in Comment
    ):
        index += 1
    return index


def _matching_paren(tokens, open_index):
    depth = 0
    for index in range(open_index, len(tokens)):
        value = tokens[index][1]
        if value == "(":
            depth += 1
        elif value == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _scalar_subquery_outer_alias(tokens, open_index):
    """括号内是 SELECT 子查询且后面带外层别名时返回该别名, 否则返回 None"""
    start = _skip_trivia(tokens, open_index + 1)
    if start >= len(tokens) or tokens[start][1].upper() != "SELECT":
        return None
    close_index = _matching_paren(tokens, open_index)
    if close_index is None:
        return None
    index = _skip_trivia(tokens, close_index + 1)
    if index >= len(tokens):
        return None
    if tokens[index][1].upper() == "AS":
        index = _skip_trivia(tokens, index + 1)
        if index >= len(tokens) or tokens[index][0] in Keyword:
            return None
    elif tokens[index][0] in Keyword or not re.match(
        r"^[A-Za-z_][\w$]*$", tokens[index][1]
    ):
        return None
    return tokens[index][1].strip('"`[]').lower() or None


def _select_list_sql(sql):
    """只保留参与返回结果的 SELECT 输出字段, 避免把表别名或条件子查询里的别名当成字段别名

    FROM 和输出字段里的子查询要保留, 外层可能直接引用里面的字段别名.
    """
    if re.search(r"\bn?q'|\\'", sql, re.I):
        # sqlparse 不能识别 Oracle 的 q'[...]' 字符串, 也不能确定 \' 是不是转义,
        # 保留整条 SQL, 宁可多脱敏
        return sql
    kept = []
    # 每层括号一个状态: (当前子句, 这一层是否参与返回结果)
    # 子句取值: query 查询开头, select 输出字段, from 表, on 关联条件, condition 其他条件
    clause, in_result = "query", True
    outer_levels = []
    previous = ""
    tokens = list(tokenize(sql))
    for index, (ttype, value) in enumerate(tokens):
        word = " ".join(value.upper().split())
        # 关键字紧跟括号时 sqlparse 会当成普通名称, 如 join(select, 所以不看类型; t.from 是字段
        keyword = word if previous != "." else ""
        if value == ")" and outer_levels:
            clause, in_result = outer_levels.pop()
        elif keyword == "SELECT":
            clause = "select"
        elif keyword == "FROM" and previous != "DISTINCT":
            # IS [NOT] DISTINCT FROM 是比较运算, 不是 FROM 子句
            clause = "from"
        elif keyword in ("WHERE", "HAVING", "GROUP BY", "ORDER BY"):
            clause = "condition"
        elif clause == "from" and keyword in ("ON", "START", "CONNECT"):
            clause = "on"
        elif clause == "on" and (word in (",", "APPLY") or keyword.endswith("JOIN")):
            clause = "from"
        elif clause != "select" and re.match(
            r"\d*(UNION|EXCEPT|INTERSECT|MINUS)\b", word
        ):
            clause = "query"
        kept.append(value if in_result and clause == "select" else " ")
        if value == "(":
            outer_levels.append((clause, in_result))
            # 条件里的子查询, 以及输出字段里的 EXISTS、IN 子查询, 都不会返回其中的字段
            drop_scalar_subquery = False
            if clause == "select" and in_result:
                outer_alias = _scalar_subquery_outer_alias(tokens, index)
                if outer_alias:
                    close_index = _matching_paren(tokens, index)
                    inner_tokens = tokens[index + 1 : close_index]
                    # 子查询又给了外层别名时, 里面的别名不是外层输出列名; 只有内层
                    # 也用了同一个别名/名字时才保留, 否则可能误脱敏同名普通字段.
                    inner_uses_alias = False
                    for inner_index, (_, inner_value) in enumerate(inner_tokens):
                        if inner_value.upper() != "AS":
                            continue
                        next_index = inner_index + 1
                        while next_index < len(inner_tokens) and (
                            inner_tokens[next_index][0] in Whitespace
                            or inner_tokens[next_index][0] in Comment
                        ):
                            next_index += 1
                        if next_index == len(inner_tokens):
                            continue
                        inner_alias = inner_tokens[next_index][1].strip('"`[]').lower()
                        if inner_alias == outer_alias:
                            inner_uses_alias = True
                            break
                    if not inner_uses_alias:
                        drop_scalar_subquery = True
            in_result = (
                in_result
                and clause not in ("on", "condition")
                and previous not in ("EXISTS", "IN")
                and not drop_scalar_subquery
            )
        if ttype not in Whitespace and ttype not in Comment:
            previous = word
    return "".join(kept)


def simple_column_mask(instance, sql_result):
    """输入的是一个resultset
    sql_result.full_sql
    sql_result.rows 查询结果列表 List , list内的item为tuple
    sql_result.column_list 查询结果字段列表 List
    返回同样结构的sql_result , error 中写入脱敏时产生的错误.
    """
    # 获取当前实例脱敏字段信息，减少循环查询，提升效率
    masking_columns = DataMaskingColumns.objects.filter(instance=instance, active=True)
    # 转换sql输出字段名为小写, 适配oracle脱敏
    sql_result_column_list = [c.lower() for c in sql_result.column_list]
    if masking_columns:
        try:
            select_list_sql = _select_list_sql(sql_result.full_sql)
            # 边收集边去重：每个输出列名只保留一次，位置也不重复，避免宽表重复处理
            column_positions = {}
            for index, column_name in enumerate(sql_result_column_list):
                column_positions.setdefault(column_name, set()).add(index)
            for mc in masking_columns:
                # 脱敏规则字段名
                column_name = mc.column_name.lower()
                # 脱敏规则字段索引信息
                masking_column_indexes = set(column_positions.get(column_name, set()))
                # 别名字段脱敏处理
                try:
                    for output_column in column_positions:
                        alias_column_regex = (
                            r'"?([^\s"]+)"?\s+(as\s+)?"?({})[",\s+]?'.format(
                                re.escape(output_column)
                            )
                        )
                        alias_column_r = re.compile(alias_column_regex, re.I)
                        # 解析原SQL查询别名字段
                        if len(column_positions[output_column]) == 1:
                            search_data = alias_column_r.search(select_list_sql)
                            alias_matches = [search_data] if search_data else []
                        else:
                            # 多列同名时, 同一个别名可能对应不同字段, 需要检查每一处
                            alias_matches = alias_column_r.finditer(select_list_sql)
                        for search_data in alias_matches:
                            # 字段名
                            _column_name = search_data.group(1).lower()
                            s_column_name = re.sub(
                                r'^"?\w+"?\."?|\.|"$', "", _column_name
                            )
                            # 别名
                            alias_name = search_data.group(3).lower()
                            # 如果字段名匹配脱敏配置字段,对此字段进行脱敏处理
                            if s_column_name == column_name:
                                masking_column_indexes.update(
                                    column_positions.get(alias_name, set())
                                )
                except:
                    pass

                for masking_column_index in sorted(masking_column_indexes):
                    # 脱敏规则
                    masking_rule = DataMaskingRules.objects.get(rule_type=mc.rule_type)
                    # 脱敏后替换字符串
                    compiled_r = re.compile(masking_rule.rule_regex, re.I | re.S)
                    replace_pattern = r""
                    for i in range(1, compiled_r.groups + 1):
                        if i == int(masking_rule.hide_group):
                            replace_pattern += r"****"
                        else:
                            replace_pattern += r"\{}".format(i)

                    rows = list(sql_result.rows)
                    for i in range(len(sql_result.rows)):
                        temp_value_list = []
                        for j in range(len(sql_result.rows[i])):
                            column_data = sql_result.rows[i][j]
                            if j == masking_column_index:
                                column_data = compiled_r.sub(
                                    replace_pattern, str(sql_result.rows[i][j])
                                )
                            temp_value_list += [column_data]
                        rows[i] = tuple(temp_value_list)
                    sql_result.rows = rows
        except Exception as e:
            sql_result.error = str(e)

    return sql_result
