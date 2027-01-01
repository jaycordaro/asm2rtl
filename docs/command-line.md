# Using asm2rtl from the command line

Follow the [installation steps](../README.md#install), then run these examples
from the repository root in the activated environment. Create a directory for
generated files first. Repeating a command replaces its output.

```sh
mkdir -p build
```

| Start with | Goal | Tool |
|---|---|---|
| ASM chart | [Generate SystemVerilog](#generate-systemverilog) | `sv_gen.py` |
| ASM chart | [Simulate a chart](#simulate-a-chart) | `asm2py.py` |
| RTL, ASM chart or state graph | [Inspect a controller](#inspect-a-controller) | `asm_fsm.py` |
| Verilog or SystemVerilog | [Import RTL](#import-rtl) | `rtl2asm.py` |
| Python function | [Schedule an algorithm across cycles](#convert-a-python-function) | `py2asm.py` |
| Python class | [Build a data plane](#build-a-data-plane) | `py2dp.py` |

## Generate SystemVerilog

```sh
python sv_gen.py examples/gcd.asm.json > build/gcd.sv
```

Open `build/gcd.sv` and look for `module gcd`. The generator writes to standard
output. The shell opens the destination before the generator runs, so use a
different filename from any RTL you want to keep.

## Simulate a chart

Generate a standalone model and run one transaction. The model only needs
the Python standard library.

```sh
python asm2py.py examples/gcd.asm.json -o build/gcd_model.py
python - <<'PY'
from build.gcd_model import Gcd

m = Gcd()
out = m.tick(start=1, a_in=48, b_in=36)
for cycle in range(1, 21):
    out = m.tick(start=0)
    if out.done:
        print(f"cycle {cycle}: gcd = {out.result}")
        assert out.result == 12
        break
else:
    raise TimeoutError("GCD did not finish within 20 cycles")
PY
```

Expect `cycle 8: gcd = 12`, counting the start pulse as cycle 0. The timeout
is for these operands. Subtraction can take many more cycles for other inputs.

Each call returns the outputs **before** the clock edge. In
[`gcd.asm.json`](../examples/gcd.asm.json), `S_DONE` drives `result = a` for
one cycle. On the next call, `ready` goes high and `result` returns to zero.
Read the result while `done` is high.

## Inspect a controller

```sh
python asm_fsm.py examples/traffic_light.sv --list
```

This prints the reset state, state actions and transitions without writing a file.
Find the two rows for `MAIN_GO`. Once the timer reaches the threshold, the
controller advances to `MAIN_SLOW` if a car is waiting. Otherwise it holds
the timer and stays green.

Choose the output format with the filename suffix:

```sh
python asm_fsm.py examples/traffic_light.sv -o build/light.fsm.json
python asm_fsm.py build/light.fsm.json -o build/light.asm.json
python asm_fsm.py build/light.fsm.json -o build/light.sv
```

Open either JSON file with **File > Open**. A state graph records transitions.
Converting it back to an ASM chart can change the arrangement of decision boxes.
See [state graph editing](../README.md#state-graph-fsm-and-asm-chart) for details.

## Import RTL

```sh
python rtl2asm.py examples/traffic_light.sv --module traffic_light --state state -o build/traffic.asm.json
```

You can omit `--module` and `--state` for this example. Use them to select a
specific module and state register in a larger design. Supply package files
before the module that uses them. Use `-I DIR` for include paths, `-D NAME=VALUE`
for macros and `-G NAME=VALUE` for parameter overrides.

Review conversion notes and **Other logic** before replacing any RTL. For
example, the importer can reorder ports, so use named port connections.
See [RTL import limitations](../README.md#rtl2asm).

## Convert a Python function

```sh
python py2asm.py examples/gcd.py -f gcd -o build/algorithm.asm.json
python asm_fsm.py build/algorithm.asm.json --list
```

Look for `result <= a` on the transition into `DONE`. This version stores the
result in a register, so it remains available after the `done` pulse.
The [hand-drawn chart](#simulate-a-chart) computes the same answer but only
drives it during the pulse.

Without `-f`, the converter selects the last function. Keep `-o` here because
the default path beside `gcd.py` already contains the hand-drawn chart.

## Build a data plane

Use a class when each call to `step()` represents exactly one clock cycle.
The following command rebuilds the multiply-accumulate data plane while
keeping the control states from the burst example.

```sh
python py2dp.py examples/mac.py -c Mac --chart examples/mac_burst.asm.json -o build/burst.asm.json
python sv_gen.py build/burst.asm.json > build/burst.sv
```

In `build/burst.sv`, look for the internal signals `clear` and `enable`.
The controller drives them and the accumulator reads them. Without `--chart`,
the converter creates a data plane with no control states.

**With `--chart` and no `-o`, the converter replaces the data plane in the
input file.** Use a separate output path to keep the original diagram.

See the [Python reference](../README.md#python) for supported types and operations.
