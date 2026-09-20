"""口令哈希封装（app/common/password.py）的契约。

核心是 bcrypt 的 72 字节上限：旧版 bcrypt 静默截断，5.0 起直接抛 ValueError。
这里把"截断"这个历史行为显式化，并保证不再向上抛异常。
"""

from __future__ import annotations

import bcrypt
import pytest

from app.common.password import BCRYPT_MAX_BYTES, hash_password, verify_password


class TestHashPassword:
    def test_returns_bcrypt_hash(self) -> None:
        hashed = hash_password("correct horse")

        assert hashed.startswith("$2b$")
        assert len(hashed) == 60

    def test_salted_differs_each_time(self) -> None:
        assert hash_password("same") != hash_password("same")

    def test_accepts_over_limit_password_without_raising(self) -> None:
        # bcrypt 5.0 直接调 hashpw 会抛 ValueError；封装必须吞掉
        hashed = hash_password("a" * 200)

        assert hashed.startswith("$2b$")

    def test_multibyte_password_over_limit(self) -> None:
        # 24 个汉字 = 72 字节，25 个就超了 —— max_length=256(字符) 挡不住这种情况
        hashed = hash_password("密" * 100)

        assert hashed.startswith("$2b$")

    def test_empty_password_hashes(self) -> None:
        # 是否允许空口令由调用方（schema 的 min_length）决定，封装本身不额外设限
        assert hash_password("").startswith("$2b$")


class TestVerifyPassword:
    def test_correct_password(self) -> None:
        assert verify_password("s3cret", hash_password("s3cret")) is True

    def test_wrong_password(self) -> None:
        assert verify_password("wrong", hash_password("s3cret")) is False

    def test_over_limit_password_does_not_raise(self) -> None:
        # 这是 bcrypt 5.0 的回归点：checkpw 对 >72 字节抛 ValueError
        hashed = hash_password("a" * 200)

        assert verify_password("a" * 200, hashed) is True

    def test_only_first_72_bytes_matter(self) -> None:
        """截断是 bcrypt 的算法语义，不是本模块引入的降级。

        超过 72 字节的部分从未参与运算，所以"72 字节前缀相同"即视为同一口令。
        这个行为必须被测试固定住：如果将来换成 Argon2，这条会失败，
        提醒作者同步更新文档里的说明。
        """
        hashed = hash_password("a" * 72 + "SECRET-TAIL-1")

        assert verify_password("a" * 72 + "SECRET-TAIL-2", hashed) is True

    def test_different_within_72_bytes(self) -> None:
        hashed = hash_password("a" * 71 + "X")

        assert verify_password("a" * 71 + "Y", hashed) is False

    @pytest.mark.parametrize("bad_hash", ["", "not-a-hash", "$2b$broken", "$1$md5$xx"])
    def test_malformed_hash_returns_false(self, bad_hash: str) -> None:
        assert verify_password("anything", bad_hash) is False

    def test_empty_password_returns_false(self) -> None:
        assert verify_password("", hash_password("s3cret")) is False

    def test_none_like_hash_returns_false(self) -> None:
        assert verify_password("x", "") is False

    def test_compatible_with_raw_bcrypt_hash(self) -> None:
        """库里历史哈希是裸 bcrypt 生成的，必须能校验。"""
        legacy = bcrypt.hashpw(b"legacy-pass", bcrypt.gensalt()).decode()

        assert verify_password("legacy-pass", legacy) is True

    def test_over_limit_against_legacy_raw_hash(self) -> None:
        """历史哈希按前 72 字节算：传入长口令也应命中。"""
        legacy = bcrypt.hashpw(b"a" * 72, bcrypt.gensalt()).decode()

        assert verify_password("a" * 200, legacy) is True


class TestConstants:
    def test_max_bytes_is_72(self) -> None:
        # bcrypt 的算法约束，不是可配置项
        assert BCRYPT_MAX_BYTES == 72
