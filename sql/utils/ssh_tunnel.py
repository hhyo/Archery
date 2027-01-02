# -*- coding:utf-8 -*-
"""
@author: EliasChiang
@license: Apache Licence
@file: ssh_tunnel.py
@time: 2020/05/09
"""

from sshtunnel import SSHTunnelForwarder
from paramiko import RSAKey, ECDSAKey, Ed25519Key, PasswordRequiredException
import io


def _load_private_key(pkey, pkey_password):
    """Load an RSA/ECDSA/Ed25519 private key from its PEM/OpenSSH content.

    Modern ``ssh-keygen`` defaults to Ed25519, while paramiko's
    ``RSAKey.from_private_key`` only handles RSA and raises
    ``SSHException: unpack requires a buffer of 4 bytes`` for other OpenSSH
    key types. Try all supported key classes first, then fall back to
    ``cryptography`` so PKCS#8 keys (``BEGIN PRIVATE KEY``) also work.
    """
    key_classes = (RSAKey, ECDSAKey, Ed25519Key)
    last_error = None
    for key_class in key_classes:
        try:
            return key_class.from_private_key(io.StringIO(pkey), password=pkey_password)
        except PasswordRequiredException:
            raise
        except Exception as e:
            last_error = e

    try:
        from cryptography.hazmat.primitives import serialization

        loaded_key = serialization.load_pem_private_key(
            pkey.encode(),
            password=pkey_password.encode() if pkey_password else None,
        )
        openssh_key = loaded_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        ).decode()
        for key_class in key_classes:
            try:
                return key_class.from_private_key(io.StringIO(openssh_key))
            except Exception as e:
                last_error = e
    except Exception as e:
        if "password" in str(e).lower():
            raise PasswordRequiredException(str(e))
    raise last_error


class SSHConnection(object):
    """
    ssh隧道连接类，用于映射ssh隧道端口到本地，连接结束时需要清理
    """

    def __init__(
        self,
        host,
        port,
        tun_host,
        tun_port,
        tun_user,
        tun_password,
        pkey,
        pkey_password,
    ):
        self.server = None
        self.host = host
        self.port = int(port)
        self.tun_host = tun_host
        self.tun_port = int(tun_port)
        self.tun_user = tun_user
        self.tun_password = tun_password

        if pkey:
            self.private_key = _load_private_key(pkey, pkey_password)
            self.server = SSHTunnelForwarder(
                ssh_address_or_host=(self.tun_host, self.tun_port),
                ssh_username=self.tun_user,
                ssh_pkey=self.private_key,
                remote_bind_address=(self.host, self.port),
            )
        else:
            self.server = SSHTunnelForwarder(
                ssh_address_or_host=(self.tun_host, self.tun_port),
                ssh_username=self.tun_user,
                ssh_password=self.tun_password,
                remote_bind_address=(self.host, self.port),
            )
        self.server.start()

    def __del__(self):
        server = getattr(self, "server", None)
        # A failed start can leave bound servers without serve_forever threads.
        # Closing those through sshtunnel blocks in socketserver.shutdown().
        if server is not None and server.is_alive:
            server.close()

    def get_ssh(self):
        """
        获取ssh映射的端口
        :param request:
        :return:
        """
        return "127.0.0.1", self.server.local_bind_port
