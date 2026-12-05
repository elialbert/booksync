from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, MetaData, Table

from booksync.db import Base


def test_constraint_names() -> None:
    metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    Table("parent", metadata, Column("id", Integer, primary_key=True))
    table = Table(
        "child",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", Integer, ForeignKey("parent.id")),
        Column("value", Integer, unique=True),
        Column("indexed", Integer, index=True),
        CheckConstraint("value > 0", name="positive_value"),
    )

    assert {constraint.name for constraint in table.constraints} == {
        "pk_child",
        "fk_child_parent_id_parent",
        "uq_child_value",
        "ck_child_positive_value",
    }
    assert {index.name for index in table.indexes} == {"ix_child_indexed"}
