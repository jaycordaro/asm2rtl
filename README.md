# asm2rtl and rtl2asm

**asm2rtl** creates SystemVerilog output from algorithmic state machine (ASM) charts or finite 
state machine (FSM) charts that you draw.  
**asm2py** supports conversion of state machines to Python.  
**rtl2asm** imports an existing state machine written in Verilog or SystemVerilog and 
converts it to and ASM or FSM diagram.  Useful for learning and understanding complex state machines
or documenting state machines in architecture documents.  The overall idea is for High Level Synthesis (HLS).
In the age of LLM-generated code, understanding the functions and interactions of complex hardware is paramount.
**py2asm** converts Python to an ASM chart.

[Quick start](#quick-start) · [Command-line guide](docs/command-line.md) ·
[Drawing](#drawing) · [Python](#python) · [RTL import and limitations](#rtl2asm)

![A GCD machine drawn in asm2rtl](docs/gcd.png)

## Install

Use Python 3.12 or later (tested with 3.14 on macOS). From a macOS or Linux shell:

```sh
git clone https://github.com/jaycordaro/asm2rtl.git
cd asm2rtl
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Run the commands below from the repository root. In a new shell, activate the
environment again with `. .venv/bin/activate`.

## Quick start

```sh
python asm2rtl.py examples/gcd.asm.json
```

1. In **ASM**, start at `S_IDLE`. When `start` is high, the two assignments below
   the decision load the operands together at the next clock edge.
2. Switch to **FSM** and select `S_CALC`. Follow the transitions that swap or
   subtract the operands. Each trip back to `S_CALC` takes one cycle. When
   `b == 0`, the machine enters `S_DONE` and presents the result with `done`.
3. Use **File > Save As** to save an editable `.asm.json` copy. Use
   **File > Export SystemVerilog** to write a `.sv` file. If you have Verilator
   on your path, **Code > Check with Verilator** checks the generated RTL.

Run `python asm2rtl.py` for a blank chart or `python asm2rtl.py examples/traffic_light.sv`
to open an existing controller. To work without the editor, follow the
[command-line guide](docs/command-line.md) to generate RTL, simulate GCD(48, 36),
or convert between RTL, charts, state graphs and Python.

## Examples

| File | What it is |
|---|---|
| [`examples/gcd.asm.json`](examples/gcd.asm.json) | chart: greatest common divisor by subtraction |
| [`examples/uart_tx.asm.json`](examples/uart_tx.asm.json) | chart: UART transmitter |
| [`examples/gcd.py`](examples/gcd.py) | Python: the same GCD as an algorithm |
| [`examples/fir.py`](examples/fir.py) | Python: 8-tap fixed-point filter with one multiplier |
| [`examples/mac.py`](examples/mac.py) | Python: multiply-accumulate as a data plane |
| [`examples/mac_burst.asm.json`](examples/mac_burst.asm.json) | chart that runs the multiply-accumulate data plane for `length` cycles |
| [`examples/traffic_light.sv`](examples/traffic_light.sv) | RTL: traffic light with a side-road sensor |
| [`examples/spi_regs.sv`](examples/spi_regs.sv) | RTL: four registers behind [spi_slave_simple](https://github.com/jaycordaro/spi_slave_simple) |

`spi_regs.sv` shows an instance being carried along: the SPI slave stays in Other logic while the
controller becomes a chart. You need `spi_slave.sv` from that repository to simulate it.

## Drawing

Read a chart from one state to the next. The current state's actions run first.
Follow each decision and apply the conditional outputs on the selected path.
All of this happens in one cycle, even if the path crosses several boxes.

If the SystemVerilog preview shows errors, check that one state is marked **Reset state**,
every exit is connected and every loop passes through a state. Declare inputs, outputs
and internal signals in **Signals**.

- S, D or C, then click: place a state, decision or conditional output.
- Drag from the dot on a block to another block: draw an arrow. Drop on empty space to create a block there.
- Double-click or Return: edit the selected block. Delete removes the selection.
- Zoom: pinch, Cmd+scroll, Cmd+plus and Cmd+minus, or the buttons at the right of the toolbar. Cmd+0 fits the chart, and it stays fitted when the window is resized until you zoom or pan. Cmd+1 is actual size.
- Pan: two-finger scroll, hold space and drag, drag with the middle button, or the Pan tool (H).
- View > Page View (Cmd+Shift+P) splits a large chart into pages. An arrow that leaves a page ends in a
  tag such as `<E_IDLE  p1`, and a tag with the same name and the page it came from marks where it arrives.
  Click a tag to follow it; the arrows at the edges, Page Up and Page Down turn pages. You can edit text and draw arrows here,
  but add and move blocks with Page View off. Pages take the shape of the window, so page numbers can
  change when it is resized. File > Export Picture can save every page as a PDF, on letter paper.
- Edit > Arrange Chart lays the chart out again.

## State graph (FSM) and ASM chart

**FSM** and **ASM** in the toolbar show the control plane as a state graph or as an ASM chart. Both are the
same machine: edit either one, and the other and the SystemVerilog follow. RTL that is imported can be seen both ways.

![The GCD machine as a state graph](docs/fsm.png)

- Double-click empty space: add a state. Drag from the dot on a state to another one, or to itself: add a
  transition. Delete removes the selection. Edit > Arrange Chart places the states again.
- Arrows say `condition / actions`. Select a state to edit its name, its actions and the table of its transitions.
- Transitions are tried from the top and the first that holds is taken; if none does, the state stays. The table then
  shows them with their full conditions, so each arrow can be read on its own.
- **(do only)** rows run their actions wherever the state goes next. A chart with many independent
  decisions in one state is shown with them, because every combination would be an arrow otherwise.
- Editing a state here draws its decisions and output boxes again; other states keep theirs. The behavior of the
  chart is kept, but not comments in boxes that are drawn again.
- A decision that reads a combinational output set by a conditional output before it cannot be shown as a transition;
  the graph then says where.

File > Export State Machine writes a `.fsm.json` file with everything of the module, and File > Open reads it. See
[listing and converting transitions](docs/command-line.md#inspect-a-controller) for the command-line equivalent.

## Control plane and data plane

The chart is the **control plane**. The **Data plane** tab beside it holds an optional block diagram in
the style of Simulink, for the datapath. It is discrete time with a fixed step: one step is one clock
cycle. Both become one module.

![The data plane of examples/mac_burst.asm.json](docs/dataplane.png)

- Drag a block from the library on the left, or double-click it. Drag from a block's output (right side)
  to an input to wire it; a new wire to an input replaces the old one. Delete removes the selection.
  Edit > Arrange Chart lays out the tab in front.
- Blocks: Inport, Constant, Gain, Sum, Product, Bit Shift, Unit Delay (with optional enable and reset
  inputs), Relational Operator, Logical Operator, Switch, Saturation, Convert, Outport.
- Wires carry plain integers. Each output is as wide as it needs to be to hold every value it can
  produce, and the type is shown on its wire. Values are cut only by Convert, by a Unit Delay with a
  type and by an Outport that drives a narrower signal. A Unit Delay in a feedback loop needs a type.
- An Inport named like a signal of the chart reads it; an Outport named like one drives it (mark it as
  internal or output in the Signals tab). Other ports become ports of the module. This is how the chart
  starts, stops and clears the datapath.
- A loop needs a Unit Delay in it. Problems with blocks are listed under the diagram with the chart's.

## Actions, one per line

| Text | Meaning |
|---|---|
| `busy` | 1 in this cycle, otherwise its default |
| `sel = 2'd3` | combinational value in this cycle |
| `cnt <= cnt + 1` | register, updates at the next clock edge |
| `for (int i = 0; i < N; i++) a[i] <= b[i]` | many transfers at the same clock edge |

A `for` loop is one action, not steps in time: everything in it happens in the same cycle. It can
hold `if`/`else`, nested loops and `begin ... end` over several lines. To repeat over clock cycles,
draw an arrow back to a state.

For an array, give its size in the Signals tab's Array column, such as `[16]` or `[N]`. Use `none`
as the reset value of a memory so tools can infer block RAM.

A signal uses either `=` or `<=` throughout the chart. If one path sets a signal twice, the later box wins.

In the Signals tab, **Reset / default** is the reset value of a register or the idle value of a
combinational signal. Blank means 0. `none` gives a register without reset, and `hold` one that
keeps its value while reset is active.

**Other logic** is SystemVerilog copied into the module beside the state machine: instances,
counters, functions. Tick a signal's Other logic box if that code drives it.

## Python

A chart whose boxes hold register transfers is an ASMD chart: state machine and datapath in one.
Such a chart can start as a Python function, and any chart can be turned into a Python model.

**Python to chart** (File > Import Python, or `py2asm.py`) takes a function like this:

    def gcd(a: "u16", b: "u16") -> "u16":
        while b != 0:
            if a < b:
                a, b = b, a
            else:
                a = a - b
        return a

- Sizes are written `"u8"`, `"s16"`, `bool`, or `"s16[8]"` for a list. Without one, a variable is 32 bits and signed.
- The hardware waits for `start`, runs, and raises `done` for one cycle with the result, which then stays.
- Variables become registers. Statements share a clock cycle until one needs a value set in that same
  cycle; then a new state starts. Each pass of a loop takes at least one cycle. For a faster clock, split long
  expressions over several statements.
- Arithmetic is exact, as in Python. Only storing a value cuts it to the size of its variable.
- It covers `if`, `while`, `for i in range(...)`, `break`, `continue`, `return`, whole-number arithmetic, `min`,
  `max`, `abs`, lists of fixed size, constants and tables in the file, and calls to functions that are a
  single `return`. No floats, slices or classes; the message names the line.
- The file is read, never run.

**Chart to Python** (File > Export Python Model, or `asm2py.py`) writes a class that behaves like the
generated SystemVerilog in every clock cycle.

Each `tick()` applies inputs, samples outputs and then clocks the registers. Omitted inputs
keep their previous values, so explicitly lower `start` after a one-cycle pulse.
The [runnable GCD example](docs/command-line.md#simulate-a-chart) shows when to read `result`.

It needs no packages. It has no X or Z: what is undefined in hardware is 0. Charts with instances or packages
cannot be exported. The model is for simulation; `py2asm.py` does not read it back. The model covers the
data plane too.

**Python to data plane** (File > Import Python with a class, or `py2dp.py`) takes a class whose
`step()` is one clock cycle. It goes into the Data plane tab of the chart that is open, which keeps its states:

    from hw import Registers, saturate

    class Mac(Registers):
        acc: "s24" = 0                      # a Unit Delay of this type

        def step(self, x: "s16", c: "s8", clear: bool, enable: bool):
            y = saturate(self.acc >> 8, "s16")
            self.acc = 0 if clear else self.acc + x * c if enable else self.acc
            return y

- Parameters become Inports, returned values Outports, attributes Unit Delays, and each operation a block.
- `Registers` (from `hw.py`) makes the class cut a stored value to its type, as the hardware does, so the
  class run as Python gives the same results as the RTL. Give an output a size with `wrap` or `saturate`.
- Supported: `+ - *`, `>>` and `<<` by a constant, `//` by a power of two, comparisons, `and`/`or`/`not` on
  conditions, `a if c else b`, `min`, `max`, `abs`, `wrap`, `saturate`, constants and one-line functions.
  No `if` statements or loops in `step()`: everything happens in one cycle.

## rtl2asm

In the editor: File > Import Verilog. On the command line:

    python rtl2asm.py pkg.sv design.sv --module ctrl --state cs -o ctrl.asm.json

Include any packages the module uses. `--state` names the state register if the wrong one is picked.
`-D NAME=VALUE` defines a macro, `-I DIR` adds an include folder and `-G NAME=VALUE` gives a parameter
another value.

It handles one, two and three process styles, enum, localparam, literal and one-hot states, and
sync or async resets. Whatever does not depend on the state, or cannot be drawn (latches, instances,
functions, loops over anything but assignments), goes to Other logic unchanged.

It stops with a message when:

- the state register has no reset, or uses the falling clock edge
- the next state comes from another register, such as a saved return state
- a port is an inout, enum, struct or interface

Differences from the original module:

- Ports are reordered: clock, reset, inputs, outputs. Connect instances by name.
- A state code the original never names goes to the reset state.
- In widths, parameter values and reset values, constants from a package are replaced by their values.
- Power-up values of signals the chart drives are dropped; the reset sets them.
- Comments inside the state machine are not kept.

## Limits

One state machine per chart; a second one in the same module stays in Other logic or as a register.
rtl2asm reads datapath logic into Other logic, not into the data plane. The data plane has one clock and
one rate, and no arrays, fractions or floating point.

## Tests

    python -m pip install -r requirements-dev.txt
    python -m pytest tests

Most tests convert a design to a chart and back, then simulate both versions side by side. The Python
tests do the same with random programs: the function, the model and the SystemVerilog have to agree.
State machines are converted both ways and have to behave the same, and random ones are checked against an
interpreter. Random data planes are checked against a simulator written from the block definitions. Those
need Icarus Verilog and Verilator, and are skipped without them.

## Project background

Most of this software was written with Claude.

## License

BSD 2-Clause, see [LICENSE](LICENSE). PyQt6, which the editor uses, has its own license (GPL or commercial).
