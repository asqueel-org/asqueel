"""Exercise the runnable example, including its second migration."""
from examples.sqlite_memory import main


def test_sqlite_memory_demo(capsys):
    main()
    output = capsys.readouterr().out
    assert "Green tea" in output and "Coffee" in output
    assert output.rindex("Coffee") < output.rindex("Green tea")
