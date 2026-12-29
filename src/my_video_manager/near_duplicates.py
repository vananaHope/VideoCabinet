"""유사 중복: 지문은 다르지만 화면과 길이가 거의 같은 영상을 그룹으로 찾고, 다른 영상이라고 한 쌍은 다시 내지 않는다."""


def migrate_dismissed_pairs(db) -> None:
    db.execute("""CREATE TABLE dismissed_duplicate_pairs (
        fp_a TEXT NOT NULL, fp_b TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (fp_a, fp_b))""")
