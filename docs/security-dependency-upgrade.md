# Security dependency update

This update targets Python 3.11 and 3.12, the versions covered by CI and the
Docker images.

| Dependency | Previous | Updated |
| --- | --- | --- |
| Requests | 2.31.0 | 2.34.2 |
| PyMySQL | 0.9.3 | 1.2.3 |
| mysql-replication | 0.22 | 1.0.17 |
| sshtunnel | 0.1.5 | 0.5.1 |
| Paramiko | transitive, unbounded | 5.1.0 |

Requests and PyMySQL replace versions affected by published security advisories.
mysql-replication moves with PyMySQL. sshtunnel 0.5.1 supports modern Paramiko
versions that no longer expose `DSSKey`. Paramiko is now declared explicitly
because Archery imports its RSA-key API directly.

PyMongo is updated separately, because it changes the minimum MongoDB version.
See [PyMongo and the minimum MongoDB version](#pymongo-and-the-minimum-mongodb-version).

## Compatibility boundaries

- The selected Requests release requires Python 3.10 or newer. The repository's
  tested Python 3.11/3.12 baseline is retained.
- PyMySQL escaping now uses `pymysql.converters.escape_string`, the supported
  location for the existing API. Escaping semantics and account/SQL validation
  rules are unchanged. Its legacy top-level import is no longer used by MySQL,
  GoInception, TDengine or slow-log handling.
- The binlog-reader dependency is upgraded with PyMySQL because version 0.22
  imports the removed `pymysql.util` module. Reader import is covered without
  starting replication or contacting a server.
  Consumers of `BinLogStreamReader` using `binlog_row_metadata=MINIMAL` must
  explicitly pass `use_column_name_cache=True` to retain named row fields;
  otherwise the updated library returns `UNKNOWN_COL*` keys. With `FULL`
  metadata, the stream supplies the column names directly. Check out-of-tree
  binlog tools before adopting this upgrade; Archery has no direct reader
  construction call site to update. No server setting is changed automatically.
- SSH password/RSA initialization is exercised against the real dependencies
  without starting a tunnel or contacting a server. Production SSH policies and
  database authentication still require integration validation before rollout.

The regression tests cover quote, backslash, control-character and Unicode
escaping, literal quoting, and SSH key discovery/forwarder initialization.
Full-suite tests use disposable internal-only MySQL/Redis services. Security
scanning of the five exact target versions is a dependency advisory check,
not a proof that all application paths or transitive dependencies are safe.

References:
- https://github.com/psf/requests/security/advisories
- https://github.com/advisories/GHSA-v9hf-5j83-6xpp
- https://pypi.org/project/sshtunnel/0.5.1/

## Isolated protocol validation

Python 3.11 checks with the selected dependencies exercised Archery's actual
`SSHConnection` wrapper against an in-process, loopback-only Paramiko server:
password and encrypted RSA authentication, a 122880-byte round trip, wrapper
cleanup, duplicate cleanup and rejected-password finalization. Failed startup
previously deadlocked in `socketserver.shutdown()` during destruction; the
wrapper now only closes servers whose forwarding threads were started and
handles private-key parse failures safely. The regression uses a timed child
process and fails on the previous wrapper.

A disposable MySQL 8.0.46 service with row logging also verified real MySQL
authentication, binlog streaming with checksum verification, INSERT/UPDATE/DELETE
values, Unicode and DECIMAL data, and resume without duplicate rows. Both FULL
metadata and MINIMAL metadata with explicit column-name caching were tested.
Default MINIMAL behavior was checked separately and yields unnamed row keys as
noted above. These checks do not establish compatibility with all MySQL/MariaDB
versions or production SSH/authentication policies.

## PyMongo and the minimum MongoDB version

| Dependency | Previous | Updated |
| --- | --- | --- |
| PyMongo | 4.6.3 | 4.20.3 |

**MongoDB 4.4 or newer is now required.** PyMongo 4.6.3 is affected by published
security advisories, and the releases with the fixes no longer support older
servers. After this upgrade Archery cannot connect to MongoDB 4.2 or older:
queries, SQL release workflows and management of those instances stop working,
and the connection test reports the version PyMongo requires.

Before upgrading Archery, check the version of every MongoDB instance and upgrade
the older ones. MongoDB 4.4 is only the compatibility minimum and has itself
reached end of life, so choose a release that MongoDB still maintains as the
upgrade target.

Archery 1.14.x can still connect to older servers, but it keeps PyMongo 4.6.3,
which is affected by these advisories. Staying on 1.14.x is not a security fix.
