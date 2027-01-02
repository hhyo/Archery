<div align="center">

# <a href="https://archerydms.com/" target="_blank" rel="noopener noreferrer">Archery</a>
<h4>SQL review and query platform</h4>

[![Django CI](https://github.com/hhyo/Archery/actions/workflows/django.yml/badge.svg)](https://github.com/hhyo/Archery/actions/workflows/django.yml)
[![Release](https://img.shields.io/github/release/hhyo/archery.svg)](https://github.com/hhyo/archery/releases/)
[![codecov](https://codecov.io/gh/hhyo/archery/branch/master/graph/badge.svg)](https://codecov.io/gh/hhyo/archery)
[![version](https://img.shields.io/pypi/pyversions/django)](https://img.shields.io/pypi/pyversions/django/)
[![version](https://img.shields.io/badge/django-4.1-brightgreen.svg)](https://docs.djangoproject.com/en/4.1/)
[![Publish Docker image](https://github.com/hhyo/Archery/actions/workflows/docker-image.yml/badge.svg)](https://github.com/hhyo/Archery/actions/workflows/docker-image.yml)
[![docker_pulls](https://img.shields.io/docker/pulls/hhyo/archery.svg)](https://hub.docker.com/r/hhyo/archery/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](http://github.com/hhyo/archery/blob/master/LICENSE)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

[简体中文](README.md) | English

[Documentation](https://archerydms.com/) | [FAQ](https://github.com/hhyo/archery/wiki/FAQ) | [Releases](https://github.com/hhyo/archery/releases/)

![](https://github.com/hhyo/Archery/wiki/images/dashboard.png)

</div>

Features
====

| Database   | Query | Review | Execute | Backup | Data dictionary | Slow logs | Sessions | Accounts | Parameters | Archiving |
|------------| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| MySQL      | √ | √ | √ | √ | √ | √ | √ | √ | √ | √ |
| MariaDB    | √ | √ | √ | √ | √ | √ | √ | √ | √ | √ |
| MsSQL      | √ | × | √ | × | √ | × | × | × | × | × |
| Redis      | √ | × | √ | × | × | × | × | × | × | × |
| PgSQL      | √ | × | √ | × | × | × | × | × | × | × |
| Oracle     | √ | √ | √ | √ | √ | × | √  | × | × | × |
| MongoDB    | √ | √  | √  | × | × | × | √  | √ | × | × |
| Phoenix    | √ | ×  | √  | × | × | × | × | × | × | × |
| ODPS       | √ | ×  | ×  | × | × | × | × | × | × | × |
| ClickHouse | √ | √  | √  | × | × | × | × | × | × | × |
| Cassandra  | √ | ×  | √  | × | × | × | × | × | × | × |
| Doris      | √ | ×  | √  | × | × | × | √ | × | × | × |
| Elasticsearch      | √ | ×  | √  | × | × | × | × | × | × | × |
| OpenSearch | √ | ×  | √  | × | × | × | × | × | × | × |
| Memcached  | √ | ×  | √  | × | × | × | × | × | × | × |
| TDengine   | √ | √  | √  | × | × | × | √ | × | × | × |
| MQTT       | √ | ×  | √  | × | × | × | × | × | × | × |
| RabbitMQ   | × | ×  | √  | × | × | × | × | × | × | × |


The interface is available in Simplified Chinese and English as of v1.15.0. Choose a language on the login page or in the navigation bar, then select Apply. See [Interface language preference](docs/language-preference.rst).

> The documentation site and wiki linked below are mostly in Chinese.

Quick start
===============
### Try it online
[Live demo](https://demo.archerydms.com)

| Username | Password |
| --- | --- |
| archer | archer |

### Version requirements
- Starting with v1.15.0, Archery's own metadata database requires MySQL 8.0.11 or later. This does not change the supported versions of managed MySQL instances.
- Managed MongoDB instances require 4.4 or later; manual installations require Python 3.11 or later (3.11/3.12 recommended).
- Existing MySQL 5.7 metadata deployments must read the [upgrade guide](docs/upgrade-v1.15.0.md) before updating; do not simply change the database image while keeping the old data directory.

### Docker
See https://github.com/hhyo/archery/wiki/docker

Manual installation
===============
[Deployment guide](https://github.com/hhyo/archery/wiki/manual)

### ClickHouse engine upgrade notes
- The ClickHouse engine now uses the HTTP protocol (`clickhouse-connect`). The instance **port must be the ClickHouse HTTP(S) port** (default `8123`, or `8443` for HTTPS), no longer the native TCP port `9000`.
- Update existing ClickHouse instances configured with port `9000` to their HTTP(S) port. When SSL is enabled use the per-instance HTTPS port; SSH tunnels forward to that instance port.
- `clickhouse-connect` is pinned to `>=1.14.0,<2.0.0`. Run `pip install -r requirements.txt` after upgrading; `clickhouse-driver` is no longer required.

Running tests
===============
```
pytest -q
# or run selected modules
pytest -q sql common sql_api
```

Dependencies
===============
### Frameworks
- [Django](https://github.com/django/django)
- [Bootstrap](https://github.com/twbs/bootstrap)
- [jQuery](https://github.com/jquery/jquery)
### Frontend components
- Menu: [metisMenu](https://github.com/onokumus/metismenu)
- Theme: [sb-admin-2](https://github.com/BlackrockDigital/startbootstrap-sb-admin-2)
- Editor: [ace](https://github.com/ajaxorg/ace)
- SQL formatting: [sql-formatter](https://github.com/zeroturnaround/sql-formatter)
- Tables: [bootstrap-table](https://github.com/wenzhixin/bootstrap-table)
- Table editing: [bootstrap-editable](https://github.com/vitalets/x-editable)
- Dropdowns: [bootstrap-select](https://github.com/snapappointments/bootstrap-select)
- File upload: [bootstrap-fileinput](https://github.com/kartik-v/bootstrap-fileinput)
- Time picker: [bootstrap-datetimepicker](https://github.com/smalot/bootstrap-datetimepicker)
- Date picker: [daterangepicker](https://github.com/dangrossman/daterangepicker)
- Switches: [bootstrap-switch](https://github.com/Bttstrp/bootstrap-switch)
- Markdown rendering: [marked](https://github.com/markedjs/marked)
### Server
- Task queue: [django-q](https://github.com/Koed00/django-q)
- MySQL connector: [mysqlclient-python](https://github.com/PyMySQL/mysqlclient-python)
- MsSQL connector: [pyodbc](https://github.com/mkleehammer/pyodbc)
- Redis connector: [redis-py](https://github.com/andymccurdy/redis-py)
- PostgreSQL connector: [psycopg2](https://github.com/psycopg/psycopg2)
- Oracle connector: [cx_Oracle](https://github.com/oracle/python-cx_Oracle)
- MongoDB connector: [pymongo](https://github.com/mongodb/mongo-python-driver) (requires MongoDB 4.4 or newer)
- Phoenix connector: [phoenixdb](https://github.com/lalinsky/python-phoenixdb)
- ODPS connector: [pyodps](https://github.com/aliyun/aliyun-odps-python-sdk)
- ClickHouse connector: [clickhouse-connect](https://github.com/ClickHouse/clickhouse-connect)
- TDengine connector: [tdengine-driver](https://github.com/taosdata/taos-connector-python)
- MQTT connector: [paho-mqtt](https://github.com/eclipse/paho.mqtt.python)
- RabbitMQ connector: [pika](https://github.com/pika/pika)
- SQL parsing, splitting and type detection: [sqlparse](https://github.com/andialbrecht/sqlparse)
- MySQL binlog parsing and rollback: [python-mysql-replication](https://github.com/noplay/python-mysql-replication)
- LDAP: [django-auth-ldap](https://github.com/django-auth-ldap/django-auth-ldap)
- Serialization: [simplejson](https://github.com/simplejson/simplejson)
- Date and time handling: [python-dateutil](https://github.com/paxan/python-dateutil)
### Feature dependencies
- Charts: [pyecharts](https://github.com/pyecharts/pyecharts)
- MySQL review, execution and backup: [goInception](https://github.com/hanchuanchuan/goInception)|[inception](https://github.com/hhyo/inception)
- MySQL index optimization: [SQLAdvisor](https://github.com/Meituan-Dianping/SQLAdvisor)
- SQL optimization and compression: [SOAR](https://github.com/XiaoMi/soar)
- My2SQL: [my2sql](https://github.com/liuhr/my2sql)
- Schema synchronization: [SchemaSync](https://github.com/hhyo/SchemaSync)
- Slow log parsing and display: [pt-query-digest](https://www.percona.com/doc/percona-toolkit/3.0/pt-query-digest.html)|[aquila_v2](https://github.com/thinkdb/aquila_v2)
- DDL on large tables: [gh-ost](https://github.com/github/gh-ost)|[pt-online-schema-change](https://www.percona.com/doc/percona-toolkit/3.0/pt-online-schema-change.html)
- MyBatis XML parsing: [mybatis-mapper2sql](https://github.com/hhyo/mybatis-mapper2sql)
- RDS management: [aliyun-openapi-python-sdk](https://github.com/aliyun/aliyun-openapi-python-sdk)
- Data encryption: [django-mirage-field](https://github.com/luojilab/django-mirage-field)


Contributing
===============
See the development plan on the project page and the dependencies above. Comment on an issue to take it, or open a pull request directly. Thank you for contributing to Archery.

Contributions include, but are not limited to:
- [Wiki documentation](https://github.com/hhyo/Archery/wiki) (open for editing)
- Bug fixes
- New features
- Code improvements
- Better test coverage

Feedback
===============
- Questions and feature requests: [Discussions](https://github.com/hhyo/Archery/discussions)
- Bug reports: [Issues](https://github.com/hhyo/archery/issues)

Acknowledgements
===============
- [archer](https://github.com/jly8866/archer) Archery is developed from archer
- [goInception](https://github.com/hanchuanchuan/goInception) A MySQL operations tool that combines review, execution, backup and rollback statement generation
- [JetBrains Open Source](https://www.jetbrains.com/opensource/?from=archery) provides free IDE licenses for the project  
  [<img src="https://resources.jetbrains.com/storage/products/company/brand/logos/jb_beam.png" width="200"/>](https://www.jetbrains.com/opensource/)
