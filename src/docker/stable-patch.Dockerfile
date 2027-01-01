FROM ghcr.io/hhyo/archery@sha256:2816f831ecc8f386c82327b3588ecf79bb75ed91fec0c267624759ba993770c4
COPY sql/offlinedownload.py /opt/archery/sql/offlinedownload.py
COPY sql/test_offlinedownload.py /opt/archery/sql/test_offlinedownload.py
