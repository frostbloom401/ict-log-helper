# How report block metadata is added

The server watches each board's `TEST_REPORTS` folder. When a new log is stable, it reads the original log and adds metadata to each `{@BLOCK...}` line in the generated report. It does not change the original file in `TEST_REPORTS`.

## Data flow

```text
TEST_REPORTS/<log>.txt
        |
        +-- BLOCK name, such as q500%fet
        |
        +-- testplan --> test group, such as Analog_Prepowered_Tests
        |
        +-- analog/<test name> --> connect commands for each test/subtest
        |
        +-- board --> map device pins to electrical net names
        |
        v
TEST_REPORTS_FULL/<log>.txt and central output/<log>.txt
```

For example, a testplan entry under `sub Analog_Prepowered_Tests` names `analog/q500%fet`. The analog source file contains subtests `OFF` and `ON`, each with `connect` commands. The converter uses the subtest recorded in the log to select the matching commands.

## Example block

```text
{@BLOCK|q500%fet|00|Analog_Prepowered_Tests|P_12V_MIDPLANE;LT_G1;UNRESOLVED: Q500.S
```

The fields after the original block name and status are added by the converter:

| Field | Source | Meaning |
|---|---|---|
| `Analog_Prepowered_Tests` | `testplan` | Routine or test group containing the test entry |
| `P_12V_MIDPLANE;LT_G1;UNRESOLVED: Q500.S` | `analog/q500%fet` plus `board` | Unique net names found for connected pins, with unresolved pins explicitly marked |

The analog file in this example connects tester channels to Q500 pins, including `connect s to pins "D"` and `connect l to pins "S"`. The board file lists device pins under electrical nets. In this board, it lists `Q500.D` under `P_12V_MIDPLANE` and `Q500.G` under `LT_G1`, so those are the net names reported for the corresponding connected pins.

`Q500.S` is reported as `UNRESOLVED` because the board file lists `Q500.S1`, `Q500.S2`, and `Q500.S3`, but the analog source asks for pin `S`. The converter requires an exact, unique pin match and does not assume `S` means one or all of `S1/S2/S3`. This avoids inventing a net assignment. The output should be read as the known connections plus one pin whose board mapping needs review.

## When metadata is missing or unusual

- `UNRESOLVED: DEVICE.PIN` means no single exact pin-to-net match was found in the board file. Check the spelling and pin naming in the analog source and board file.
- `UNRESOLVED` as the group means no matching testplan group was found.
- An empty node field with a mapping note means the source or subtest could not be matched, so the converter omitted nodes instead of guessing.
- If the same test name appears in multiple testplan groups or multiple source files, the converter records a mapping issue because the match may be ambiguous.
- Tester channel letters such as `s`, `a`, `i`, and `l` are used to find the connected device pins. They are not printed as board net names.

The generated report also includes the original raw log in its `Raw log` sheet when Excel output is selected. TXT mode keeps the source log content and enriches block lines in the generated copy.
