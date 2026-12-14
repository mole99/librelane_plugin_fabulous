import os
import yaml
import pathlib
from decimal import Decimal
from typing import Callable, List, Literal, Mapping, Tuple, Union, Optional, Dict, Any
from librelane.steps import Step, OdbpyStep, OpenROADStep
from librelane.steps.step import (
    ViewsUpdate,
    MetricsUpdate,
)
from librelane.flows import Flow, FlowError
from librelane.state import DesignFormat, State
from librelane.common import Path
from librelane.config import Variable
from librelane.logging import (
    verbose,
    debug,
    info,
    rule,
    success,
    warn,
    err,
    subprocess,
)
from librelane.steps import (
    Yosys,
    OpenROAD,
    Magic,
    KLayout,
    Odb,
    Netgen,
    Checker,
    Verilator,
    Misc,
)
from librelane.steps.common import (
    grt_variables,
    io_layer_variables,
    rsz_variables,
)

from fabulous.fabric_generator.parser import parse_csv
from fabulous.fabric_generator.gen_fabric.gen_switchmatrix import genTileSwitchMatrix
from fabulous.fabric_generator.gen_fabric.gen_configmem import generate_tile_config_mem
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.gen_fabric.gen_tile import (
    generateSuperTile,
    generateTile,
)
from fabulous.fabric_definition.define import ConfigBitMode, MultiplexerStyle, IO, Side
from fabulous.fabric_definition.port import Port
from fabulous.fabric_definition.configmem import ConfigMem
from fabulous.fabulous_settings import init_context

__dir__ = os.path.dirname(os.path.abspath(__file__))
_migrate_unmatched_io = lambda x: "unmatched_design" if x else "none"


DesignFormat(
    "fabulous",
    "v",
    "FABulous tile netlist",
    alts=["FABULOUS_NETLIST"],
    multiple=True,
).register()

DesignFormat(
    "fabulous",
    "v",
    "FABulous tile switch matrix",
    alts=["FABULOUS_SWITCH_MATRIX"],
    multiple=True,
).register()

DesignFormat(
    "fabulous",
    "v",
    "FABulous tile config memory",
    alts=["FABULOUS_CONFIG_MEMORY"],
    multiple=True,
).register()


@Step.factory.register()
class FABulousIOPlacement(OdbpyStep):
    """
    Places I/O pins using a custom script, which uses a "pin order configuration"
    file.

    Check the reference documentation for the structure of said file.
    """

    id = "Odb.FABulousIOPlacement"
    name = "FABulous I/O Placement"
    long_name = "FABulous I/O Pin Placement Script"

    config_vars = io_layer_variables + [
        Variable(
            "IO_PIN_V_LENGTH",
            Optional[Decimal],
            """
            The length of the pins with a north or south orientation. If unspecified by a PDK, the script will use whichever is higher of the following two values:
                * The pin width
                * The minimum value satisfying the minimum area constraint given the pin width
            """,
            units="µm",
            pdk=True,
        ),
        Variable(
            "IO_PIN_H_LENGTH",
            Optional[Decimal],
            """
            The length of the pins with an east or west orientation. If unspecified by a PDK, the script will use whichever is higher of the following two values:
                * The pin width
                * The minimum value satisfying the minimum area constraint given the pin width
            """,
            units="µm",
            pdk=True,
        ),
        Variable(
            "IO_PIN_ORDER_CFG",
            Optional[Path],
            "Path to a custom pin configuration file.",
            deprecated_names=["FP_PIN_ORDER_CFG"],
        ),
        Variable(
            "ERRORS_ON_UNMATCHED_IO",
            Literal["none", "unmatched_design", "unmatched_cfg", "both"],
            "Controls whether to emit an error in: no situation, when pins exist in the design that do not exist in the config file, when pins exist in the config file that do not exist in the design, and both respectively. `both` is recommended, as the default is only for backwards compatibility with librelane 1.",
            default="unmatched_design",  # Backwards compatible with librelane 1
            deprecated_names=[
                ("QUIT_ON_UNMATCHED_IO", _migrate_unmatched_io),
            ],
        ),
    ]

    def get_script_path(self):
        return os.path.join(os.path.dirname(__file__), "scripts", "io_place.py")

    def get_command(self) -> List[str]:
        length_args = []
        if self.config["IO_PIN_V_LENGTH"] is not None:
            length_args += ["--ver-length", self.config["IO_PIN_V_LENGTH"]]
        if self.config["IO_PIN_H_LENGTH"] is not None:
            length_args += ["--hor-length", self.config["IO_PIN_H_LENGTH"]]

        return (
            super().get_command()
            + [
                "--config",
                self.config["IO_PIN_ORDER_CFG"],
                "--hor-layer",
                self.config["IO_PIN_H_LAYER"],
                "--ver-layer",
                self.config["IO_PIN_V_LAYER"],
                "--hor-width-mult",
                str(self.config["IO_PIN_V_THICKNESS_MULT"]),
                "--ver-width-mult",
                str(self.config["IO_PIN_H_THICKNESS_MULT"]),
                "--hor-extension",
                str(self.config["IO_PIN_H_EXTENSION"]),
                "--ver-extension",
                str(self.config["IO_PIN_V_EXTENSION"]),
                "--unmatched-error",
                self.config["ERRORS_ON_UNMATCHED_IO"],
            ]
            + length_args
        )

    def run(self, state_in, **kwargs) -> Tuple[ViewsUpdate, MetricsUpdate]:
        if self.config["IO_PIN_ORDER_CFG"] is None:
            info("No custom floorplan file configured, skipping…")
            return {}, {}
        return super().run(state_in, **kwargs)


@Step.factory.register()
class AddBuffers(OpenROADStep):
    """
    Adds buffers to a global-placed ODB file.
    """

    id = "OpenROAD.AddBuffers"
    name = "Add Buffers (Post-Global Placement)"

    config_vars = (
        OpenROADStep.config_vars
        + grt_variables
        + rsz_variables
        + [
            Variable(
                "DESIGN_REPAIR_BUFFER_INPUT_PORTS",
                bool,
                "Specifies whether or not to insert buffers on input ports when design repairs are run.",
                default=True,
                deprecated_names=["PL_RESIZER_BUFFER_INPUT_PORTS"],
            ),
            Variable(
                "DESIGN_REPAIR_BUFFER_OUTPUT_PORTS",
                bool,
                "Specifies whether or not to insert buffers on input ports when design repairs are run.",
                default=True,
                deprecated_names=["PL_RESIZER_BUFFER_OUTPUT_PORTS"],
            ),
            Variable(
                "DESIGN_REPAIR_REMOVE_BUFFERS",
                bool,
                "Invokes OpenROAD's remove_buffers command to remove buffers from synthesis, which gives OpenROAD more flexibility when buffering nets.",
                default=False,
            ),
        ]
    )

    def run(
        self,
        state_in,
        **kwargs,
    ) -> Tuple[ViewsUpdate, MetricsUpdate]:
        kwargs, env = self.extract_env(kwargs)
        return super().run(
            state_in,
            corners=self.config["RSZ_CORNERS"] or self.config["STA_CORNERS"],
            env=env,
            **kwargs,
        )

    def get_script_path(self):
        return os.path.join(os.path.dirname(__file__), "scripts", "add_buffers.tcl")


Classic = Flow.factory.get("Classic")


@Flow.factory.register()
class FABulousTile(Classic):
    Substitutions = [
        # Replace with FABulous IO Placement
        ("Odb.CustomIOPlacement", FABulousIOPlacement),
        # Disable STA
        ("OpenROAD.STAPrePNR", None),
        ("OpenROAD.STAMidPNR", None),
        ("OpenROAD.STAMidPNR", None),
        ("OpenROAD.STAMidPNR", None),
        ("OpenROAD.STAMidPNR", None),
        ("OpenROAD.STAPostPNR", None),
        # Don't resize/repair any buffers
        ("OpenROAD.Resizer*", None),
        ("OpenROAD.RepairDesign*", None),
        # But do add buffers if explicitly wished
        ("+Odb.ApplyDEFTemplate", AddBuffers),
    ]

    config_vars = Classic.config_vars + [
        Variable(
            "FABULOUS_EXTERNAL_SIDE",
            Optional[Literal["N", "E", "S", "W"]],
            """
            The side of the macro at which the external pins are placed.
            """,
        ),
        Variable(
            "FABULOUS_SUPERTILE",
            Optional[bool],
            """
            Is the tile a supertile?
            """,
            default=False,
        ),
        Variable(
            "FABULOUS_DISABLE_USER_CLOCK",
            bool,
            """
            Disable the built-in global user clock. If disabled,
            the clock needs to be routed through normal fabric routing.
            """,
            default=True,
        ),
        Variable(
            "FABULOUS_PRESERVE_LIST_ORDER",
            bool,
            """
            Whether to preserve the mux input order from each tile's `.list`
            file in the generated switch matrix CSV. When `False` (default),
            every connection is written as `1` and order is determined by
            CSV-column position when read back.
            """,
            default=True,
        ),
        Variable(
            "FABULOUS_CONFIG_BIT_MODE",
            ConfigBitMode,
            "Config-bit storage mode used when regenerating the tile switch "
            "matrix and config memory. Must match the parent fabric; the "
            "standalone tile flow has no fabric to read it from.",
            default=ConfigBitMode.FRAME_BASED,
        ),
        Variable(
            "FABULOUS_MULTIPLEXER_STYLE",
            MultiplexerStyle,
            "Multiplexer implementation style used when regenerating the tile "
            "switch matrix. Must match the parent fabric.",
            default=MultiplexerStyle.CUSTOM,
        ),
        Variable(
            "FABULOUS_TILE_DIR",
            Path,
            """
            Path to the tile directory where the tile CSV file is located.
            """,
        ),
        Variable(
            "FABULOUS_MERGE_EXTERNAL_SIDE",
            bool,
            """
            Merge the pin segments on FABULOUS_EXTERNAL_SIDE. This makes it possible to fit more pins on one side.
            """,
            default=False,
        ),
    ]

    def run(
        self,
        initial_state: State,
        **kwargs,
    ) -> Tuple[State, List[Step]]:
        step_list: List[Step] = []

        info(f"VERILOG_FILES: {self.config['VERILOG_FILES']}")
        info(f"FABULOUS_TILE_DIR: {self.config['FABULOUS_TILE_DIR']}")

        verilog_files = self.config["VERILOG_FILES"]

        config_bit_mode = ConfigBitMode(self.config["FABULOUS_CONFIG_BIT_MODE"])
        multiplexer_style = MultiplexerStyle(self.config["FABULOUS_MULTIPLEXER_STYLE"])

        # Create a dummy fabric
        # TODO FABulous should be able to create tiles without a fabric
        csv_file = os.path.join(self.run_dir, "fabric.csv")

        # If supertile get the individual tiles
        supertile_tiles = []
        if self.config["FABULOUS_SUPERTILE"]:
            with open(
                os.path.join(
                    self.config["FABULOUS_TILE_DIR"],
                    self.config["DESIGN_NAME"] + ".csv",
                ),
                "r",
            ) as f:
                f.readline()  # Skip SuperTILE header

                while "EndSuperTILE" not in (line := f.readline()):
                    line = line.strip()
                    tiles = line.split(",")
                    for tile in tiles:
                        if tile != "":
                            supertile_tiles.append(tile)

        print(f"supertile_tiles: {supertile_tiles}")

        with open(csv_file, "w") as f:
            f.write("FabricBegin\n")

            name = self.config["DESIGN_NAME"]

            # Only 1x2 supported for now
            if self.config["FABULOUS_SUPERTILE"]:
                for tile in supertile_tiles:
                    f.write(f"{tile}\n")
            else:
                f.write(f"{name}\n")

            f.write("FabricEnd\n")
            f.write("ParametersBegin\n")

            f.write("ConfigBitMode,frame_based\n")  # default is FlipFlopChain
            f.write("GenerateDelayInSwitchMatrix,80\n")
            f.write("MultiplexerStyle,custom\n")
            f.write(
                f'SuperTileEnable,{"TRUE" if self.config["FABULOUS_SUPERTILE"] else "FALSE"}\n'
            )  # TRUE/FALSE
            f.write(f'DisableUserCLK,{"TRUE" if self.config["FABULOUS_DISABLE_USER_CLOCK"] else "FALSE"}\n')
            f.write(f'PreserveListOrder,{"TRUE" if self.config["FABULOUS_PRESERVE_LIST_ORDER"] else "FALSE"}\n')

            if self.config["FABULOUS_SUPERTILE"]:
                for tile in supertile_tiles:
                    f.write(
                        f'Tile,{os.path.abspath(os.path.join(self.config["FABULOUS_TILE_DIR"], tile, f"{tile}.csv"))}\n'
                    )
                f.write(
                    f'Supertile,{os.path.abspath(os.path.join(self.config["FABULOUS_TILE_DIR"], self.config["DESIGN_NAME"] + ".csv"))}\n'
                )
            else:
                f.write(
                    f'Tile,{os.path.abspath(os.path.join(self.config["FABULOUS_TILE_DIR"], self.config["DESIGN_NAME"] + ".csv"))}\n'
                )

            f.write("ParametersEnd\n")

        # Unfortunately necessary
        os.environ["FAB_PROJ_DIR"] = "."

        init_context(api_mode=True)

        self.writer = VerilogCodeGenerator()
        self.fabric = parse_csv.parseFabricCSV(pathlib.Path(csv_file))
        self.fabric.name = "fabulous_fabric"

        tileByFabric = list(self.fabric.tileDic.keys())
        superTileByFabric = list(self.fabric.superTileDic.keys())
        allTile = list(set(tileByFabric + superTileByFabric))

        info(f"Tiles used by fabric: {allTile}")

        is_supertile = False
        if self.config["DESIGN_NAME"] in self.fabric.superTileDic:
            is_supertile = True

        # Ports for pin placement
        north_ports_sides: List[List[str]] = []
        east_ports_sides: List[List[str]] = []
        south_ports_sides: List[List[str]] = []
        west_ports_sides: List[List[str]] = []

        if not is_supertile:

            tile = self.fabric.getTileByName(self.config["DESIGN_NAME"])

            # Gen switch matrix
            switch_matrix_path = os.path.join(
                self.config["FABULOUS_TILE_DIR"],
                f"{self.config['DESIGN_NAME']}_switch_matrix.v",
            )
            self.writer.outFileName = pathlib.Path(switch_matrix_path)
            genTileSwitchMatrix(
                self.writer,
                tile,
                switch_matrix_debug_signal=False,
                multiplexer_style=multiplexer_style,
            )

            verilog_files.append(switch_matrix_path)
            initial_state = State(
                copying=initial_state,
                overrides={
                    "FABULOUS_SWITCH_MATRIX": initial_state.get(
                        "FABULOUS_SWITCH_MATRIX", []
                    )
                    + [Path(switch_matrix_path)]
                },
            )

            # Gen config mem
            config_mem_path = os.path.join(
                self.config["FABULOUS_TILE_DIR"],
                f"{self.config['DESIGN_NAME']}_ConfigMem.v",
            )
            self.writer.outFileName = pathlib.Path(config_mem_path)
            generate_tile_config_mem(self.writer, tile, config_bit_mode=config_bit_mode)

            # Termination tiles have no config bits, therefore no config mem is generated
            if pathlib.Path(
                os.path.join(
                    self.config["FABULOUS_TILE_DIR"],
                    f"{self.config['DESIGN_NAME']}_ConfigMem.csv",
                )
            ).exists():
                verilog_files.append(config_mem_path)
                initial_state = State(
                    copying=initial_state,
                    overrides={
                        "FABULOUS_CONFIG_MEMORY": initial_state.get(
                            "FABULOUS_CONFIG_MEMORY", []
                        )
                        + [Path(config_mem_path)]
                    },
                )

            # Gen tile
            info(f"Generating tile {self.config['DESIGN_NAME']}")
            tile_netlist_path = os.path.join(
                self.config["FABULOUS_TILE_DIR"], f"{self.config['DESIGN_NAME']}.v"
            )
            self.writer.outFileName = pathlib.Path(tile_netlist_path)
            generateTile(
                self.writer,
                tile,
                disable_user_clk=True,
                config_bit_mode=config_bit_mode,
            )
            verilog_files.append(tile_netlist_path)
            initial_state = State(
                copying=initial_state,
                overrides={
                    "FABULOUS_NETLIST": initial_state.get("FABULOUS_NETLIST", [])
                    + [Path(tile_netlist_path)]
                },
            )

            info(f"Generated tile {self.config['DESIGN_NAME']}")

            info(tile)

            # Add BELs to verilog files
            for bel in tile.bels:
                if not os.path.relpath(bel.src) in verilog_files:
                    verilog_files.append(os.path.relpath(bel.src))

            # Check external pins side
            for bel in tile.bels:
                if (bel.external_input_ports or bel.external_output_ports) and not self.config[
                    "FABULOUS_EXTERNAL_SIDE"
                ]:
                    err("Please specify FABULOUS_EXTERNAL_SIDE")

            # Get the ports for the tile

            # NORTH ports
            north_ports = []

            if self.config["FABULOUS_EXTERNAL_SIDE"] == "N":
                for bel in tile.bels:
                    info(bel.input_ports)
                    info(bel.output_ports)
                    info(bel.external_input_ports)
                    info(bel.external_output_ports)

                    north_ports.extend([port.name for port in bel.external_input_ports])
                    north_ports.extend([port.name for port in bel.external_output_ports])

            for port in [
                port for port in tile.getNorthSidePorts() if port.io_direction == IO.OUTPUT
            ]:
                if port.wire_count * abs(port.y_offset) > 1:
                    north_ports.append(f"{port.name}\\[.*\\]")
                else:
                    north_ports.append(port.name)

            for port in [
                port for port in tile.getNorthSidePorts() if port.io_direction == IO.INPUT
            ]:
                if port.wire_count * abs(port.y_offset) > 1:
                    north_ports.append(f"{port.name}\\[.*\\]")
                else:
                    north_ports.append(port.name)

            north_ports.append("FrameStrobe_O\\[.*\\]")

            # EAST ports
            east_ports = []

            if self.config["FABULOUS_EXTERNAL_SIDE"] == "E":
                for bel in tile.bels:
                    info(bel.input_ports)
                    info(bel.output_ports)
                    info(bel.external_input_ports)
                    info(bel.external_output_ports)

                    east_ports.extend([port.name for port in bel.external_input_ports])
                    east_ports.extend([port.name for port in bel.external_output_ports])

            for port in [
                port for port in tile.getEastSidePorts() if port.io_direction == IO.INPUT
            ]:
                if port.wire_count * abs(port.x_offset) > 1:
                    east_ports.append(f"{port.name}\\[.*\\]")
                else:
                    east_ports.append(port.name)

            for port in [
                port for port in tile.getEastSidePorts() if port.io_direction == IO.OUTPUT
            ]:
                if port.wire_count * abs(port.x_offset) > 1:
                    east_ports.append(f"{port.name}\\[.*\\]")
                else:
                    east_ports.append(port.name)

            east_ports.append(f"FrameData_O\\[.*\\]")

            # SOUTH ports
            south_ports = []

            if self.config["FABULOUS_EXTERNAL_SIDE"] == "S":
                for bel in tile.bels:
                    info(bel.input_ports)
                    info(bel.output_ports)
                    info(bel.external_input_ports)
                    info(bel.external_output_ports)

                    south_ports.extend([port.name for port in bel.external_input_ports])
                    south_ports.extend([port.name for port in bel.external_output_ports])

            for port in [
                port for port in tile.getSouthSidePorts() if port.io_direction == IO.INPUT
            ]:
                if port.wire_count * abs(port.y_offset) > 1:
                    south_ports.append(f"{port.name}\\[.*\\]")
                else:
                    south_ports.append(port.name)

            for port in [
                port for port in tile.getSouthSidePorts() if port.io_direction == IO.OUTPUT
            ]:
                if port.wire_count * abs(port.y_offset) > 1:
                    south_ports.append(f"{port.name}\\[.*\\]")
                else:
                    south_ports.append(port.name)

            south_ports.append("FrameStrobe\\[.*\\]")

            # WEST ports
            west_ports = []

            if self.config["FABULOUS_EXTERNAL_SIDE"] == "W":
                for bel in tile.bels:
                    info(bel.input_ports)
                    info(bel.output_ports)
                    info(bel.external_input_ports)
                    info(bel.external_output_ports)

                    west_ports.extend([port.name for port in bel.external_input_ports])
                    west_ports.extend([port.name for port in bel.external_output_ports])

            for port in [
                port for port in tile.getWestSidePorts() if port.io_direction == IO.OUTPUT
            ]:
                if port.wire_count * abs(port.x_offset) > 1:
                    west_ports.append(f"{port.name}\\[.*\\]")
                else:
                    west_ports.append(port.name)

            for port in [
                port for port in tile.getWestSidePorts() if port.io_direction == IO.INPUT
            ]:
                if port.wire_count * abs(port.x_offset) > 1:
                    west_ports.append(f"{port.name}\\[.*\\]")
                else:
                    west_ports.append(port.name)

            west_ports.append(f"FrameData\\[.*\\]")

            # A single tile only has 1 side per direction
            north_ports_sides.append(north_ports)
            east_ports_sides.append(east_ports)
            south_ports_sides.append(south_ports)
            west_ports_sides.append(west_ports)

        else:

            # Get the supertile
            supertile = self.fabric.getSuperTileByName(self.config["DESIGN_NAME"])

            for tile in supertile.tiles:

                # Gen switch matrix
                switch_matrix_path = os.path.join(
                    self.config["FABULOUS_TILE_DIR"],
                    tile.name,
                    f"{tile.name}_switch_matrix.v",
                )
                self.writer.outFileName = pathlib.Path(switch_matrix_path)
                genTileSwitchMatrix(
                    self.writer,
                    tile,
                    switch_matrix_debug_signal=False,
                    multiplexer_style=multiplexer_style,
                )
                verilog_files.append(switch_matrix_path)
                initial_state = State(
                    copying=initial_state,
                    overrides={
                        "FABULOUS_SWITCH_MATRIX": initial_state.get(
                            "FABULOUS_SWITCH_MATRIX", []
                        )
                        + [Path(switch_matrix_path)]
                    },
                )

                # Gen config mem
                config_mem_path = os.path.join(
                    self.config["FABULOUS_TILE_DIR"],
                    tile.name,
                    f"{tile.name}_ConfigMem.v",
                )
                self.writer.outFileName = pathlib.Path(config_mem_path)

                # TODO: for some reason the tiles of supertiles are not properly initialized:
                #       config_mem is missing frame_bits_per_row/max_frames_per_col, so we set 
                #       it here. parseFabricCSV is probably the root of the evil
                tile.config_mem = ConfigMem.default(
                    0,
                    frame_bits_per_row=32,
                    max_frames_per_col=20,
                    source=tile.config_mem.source,
                )
                
                generate_tile_config_mem(self.writer, tile, config_bit_mode=config_bit_mode)

                # Termination tiles have no config bits, therefore no config mem is generated
                if pathlib.Path(
                    os.path.join(
                        self.config["FABULOUS_TILE_DIR"],
                        tile.name,
                        f"{tile.name}_ConfigMem.csv",
                    )
                ).exists():
                    verilog_files.append(config_mem_path)
                    initial_state = State(
                        copying=initial_state,
                        overrides={
                            "FABULOUS_CONFIG_MEMORY": initial_state.get(
                                "FABULOUS_CONFIG_MEMORY", []
                            )
                            + [Path(config_mem_path)]
                        },
                    )

                # Gen tile
                info(f"Generating tile {tile.name}")
                tile_netlist_path = os.path.join(
                    self.config["FABULOUS_TILE_DIR"], tile.name, f"{tile.name}.v"
                )
                self.writer.outFileName = pathlib.Path(tile_netlist_path)
                generateTile(
                    self.writer,
                    tile,
                    disable_user_clk=True,
                    config_bit_mode=config_bit_mode,
                )
                verilog_files.append(tile_netlist_path)
                initial_state = State(
                    copying=initial_state,
                    overrides={
                        "FABULOUS_NETLIST": initial_state.get("FABULOUS_NETLIST", [])
                        + [Path(tile_netlist_path)]
                    },
                )

                info(f"Generated tile {tile.name}")

                info(tile)

                # Add BELs to verilog files
                for bel in tile.bels:
                    if not os.path.relpath(bel.src) in verilog_files:
                        verilog_files.append(os.path.relpath(bel.src))

            # Gen super tile
            info(f"Generating tile {self.config['DESIGN_NAME']}")
            tile_netlist_path = os.path.join(
                self.config["FABULOUS_TILE_DIR"], f"{self.config['DESIGN_NAME']}.v"
            )
            self.writer.outFileName = pathlib.Path(tile_netlist_path)
            generateSuperTile(
                self.writer,
                supertile,
                disable_user_clk=True,
                config_bit_mode=config_bit_mode,
            )
            info(f"Generated tile {self.config['DESIGN_NAME']}")
            verilog_files.append(tile_netlist_path)
            initial_state = State(
                copying=initial_state,
                overrides={
                    "FABULOUS_NETLIST": initial_state.get("FABULOUS_NETLIST", [])
                    + [Path(tile_netlist_path)]
                },
            )

            portsAround = supertile.get_ports_around_tile()
            info(f"SuperTile portsAround: {portsAround}")

            port_sides_dict = {
                "N": north_ports_sides,
                "E": east_ports_sides,
                "S": south_ports_sides,
                "W": west_ports_sides,
            }

            # New algorithm TODO

            for y, row in enumerate(supertile.tileMap):
                for x, _tile in enumerate(row):

                    prefix = f"Tile_X{x}Y{y}_"

                    side_to_direction = {
                        "N": Side.NORTH,
                        "E": Side.EAST,
                        "S": Side.SOUTH,
                        "W": Side.WEST,
                    }

                    for side in [
                        Side.NORTH,
                        Side.EAST,
                        Side.SOUTH,
                        Side.WEST,
                    ]:  # ["N", "E", "S", "W"]:
                        # The ports to add for this side
                        ports = []

                        # Check if there are ports to add
                        print(f"Checking {x},{y} {Side.NORTH}")

                        if f"{x},{y}" in portsAround:
                            ports_sides = portsAround[f"{x},{y}"]

                            # Remove empty ports sides
                            ports_sides = [
                                ports_side for ports_side in ports_sides if ports_side
                            ]

                            for ports_side in ports_sides:

                                # Port directions must be inverted for two facing sides
                                # so that BEG and END ports match up
                                port_direction_first = (
                                    IO.OUTPUT
                                    if side == Side.NORTH or side == Side.WEST
                                    else IO.INPUT
                                )
                                port_direction_second = (
                                    IO.INPUT
                                    if side == Side.NORTH or side == Side.WEST
                                    else IO.OUTPUT
                                )

                                # First list all port_direction_first ports
                                for port in ports_side:
                                    wire_offset = (
                                        abs(port.y_offset)
                                        if side == Side.NORTH or side == Side.SOUTH
                                        else abs(port.x_offset)
                                    )

                                    if (
                                        port.side_of_tile == side
                                        and port.io_direction == port_direction_first
                                    ):
                                        if port.wire_count * wire_offset > 1:
                                            ports.append(f"{prefix}{port.name}\\[.*\\]")
                                        else:
                                            ports.append(prefix + port.name)

                                # Then the port_direction_second ports
                                for port in ports_side:
                                    wire_offset = (
                                        abs(port.y_offset)
                                        if side == Side.NORTH or side == Side.SOUTH
                                        else abs(port.x_offset)
                                    )

                                    if (
                                        port.side_of_tile == side
                                        and port.io_direction == port_direction_second
                                    ):
                                        if port.wire_count * wire_offset > 1:
                                            ports.append(f"{prefix}{port.name}\\[.*\\]")
                                        else:
                                            ports.append(prefix + port.name)

                        # Now add configuration ports + clock
                        if side == Side.NORTH:
                            ports.append(prefix + "FrameStrobe_O\\[.*\\]")

                        if side == Side.SOUTH:
                            ports.append(prefix + "FrameStrobe\\[.*\\]")

                        if side == Side.EAST:
                            ports.append(prefix + "FrameData_O\\[.*\\]")

                        if side == Side.WEST:
                            ports.append(prefix + "FrameData\\[.*\\]")

                        # Now let's check whether the tile is actually at
                        # the edge of the supertile and we should emit the ports
                        if side == Side.WEST and (
                            x == 0 or supertile.tileMap[y][x - 1] == None
                        ):
                            port_sides_dict["W"].append(ports)

                        if side == Side.EAST and (
                            x == len(supertile.tileMap[y]) - 1
                            or supertile.tileMap[y][x + 1] == None
                        ):
                            port_sides_dict["E"].append(ports)

                        if side == Side.NORTH and (
                            y == 0 or supertile.tileMap[y - 1][x] == None
                        ):
                            port_sides_dict["N"].append(ports)

                        if side == Side.SOUTH and (
                            y == len(supertile.tileMap) - 1
                            or supertile.tileMap[y + 1][x] == None
                        ):
                            port_sides_dict["S"].append(ports)

            # Finally, add external ports
            if self.config["FABULOUS_EXTERNAL_SIDE"]:
                ports = []
                ports.extend([port.name for port in bel.external_input_ports])
                ports.extend([port.name for port in bel.external_output_ports])

                port_sides_dict[self.config["FABULOUS_EXTERNAL_SIDE"]].append(ports)

        info(f"north_ports_sides: {north_ports_sides}")
        info(f"east_ports_sides: {east_ports_sides}")
        info(f"south_ports_sides: {south_ports_sides}")
        info(f"west_ports_sides: {west_ports_sides}")
        
        # A slight hack: merge the pin segments of the
        # external side to fit in more pins.
        if self.config["FABULOUS_MERGE_EXTERNAL_SIDE"]:
            merged_side = []

            # Super ugly - clean up!
            if self.config["FABULOUS_EXTERNAL_SIDE"] == "N":
                for side in north_ports_sides:
                    merged_side.extend(side)
                north_ports_sides = [merged_side]
            if self.config["FABULOUS_EXTERNAL_SIDE"] == "E":
                for side in east_ports_sides:
                    merged_side.extend(side)
                east_ports_sides = [merged_side]
            if self.config["FABULOUS_EXTERNAL_SIDE"] == "S":
                for side in south_ports_sides:
                    merged_side.extend(side)
                south_ports_sides = [merged_side]
            if self.config["FABULOUS_EXTERNAL_SIDE"] == "W":
                for side in west_ports_sides:
                    merged_side.extend(side)
                west_ports_sides = [merged_side]

        """
        # Create port files that can be read by the io_place script
        pin_file_old = os.path.join(self.run_dir, "pins_old.cfg")
        with open(pin_file_old, "w") as f:
            f.write(f"#N\n\n")

            for port_side in north_ports_sides:
                for port in port_side:
                    f.write(f"{port}\n")

            # f.write('Tile_X0Y0_FrameStrobe_O\\[.*\\]\n')

            f.write(f"\n#E\n\n")

            for port_side in east_ports_sides:
                for port in port_side:
                    f.write(f"{port}\n")

            # f.write(f'Tile_X0Y0_FrameData_O\\[.*\\]\n')
            # f.write(f'Tile_X0Y1_FrameData_O\\[.*\\]\n')

            f.write(f"\n#S\n\n")

            for port_side in south_ports_sides:
                for port in port_side:
                    f.write(f"{port}\n")

            # f.write('Tile_X0Y1_FrameStrobe\\[.*\\]\n')

            f.write(f"\n#W\n\n")

            for port_side in west_ports_sides:
                for port in port_side:
                    f.write(f"{port}\n")

            # f.write(f'Tile_X0Y0_FrameData\\[.*\\]\n')
            # f.write(f'Tile_X0Y1_FrameData\\[.*\\]\n')

        """

        pins_dict = {"N": [], "E": [], "S": [], "W": []}

        # TODO reverse?
        for port_side in north_ports_sides:
            pins_dict["N"].append(
                {
                    "min_distance": None,
                    "reverse_result": False,
                    "pins": port_side,
                    "sort_mode": "bus_major",
                }
            )

        for port_side in reversed(east_ports_sides):
            pins_dict["E"].append(
                {
                    "min_distance": None,
                    "reverse_result": False,
                    "pins": port_side,
                    "sort_mode": "bus_major",
                }
            )

        # TODO reverse?
        for port_side in south_ports_sides:
            pins_dict["S"].append(
                {
                    "min_distance": None,
                    "reverse_result": False,
                    "pins": port_side,
                    "sort_mode": "bus_major",
                }
            )

        for port_side in reversed(west_ports_sides):
            pins_dict["W"].append(
                {
                    "min_distance": None,
                    "reverse_result": False,
                    "pins": port_side,
                    "sort_mode": "bus_major",
                }
            )

        pin_file = os.path.join(self.run_dir, "pins.yaml")
        with open(pin_file, "w") as file:
            yaml.dump(pins_dict, file)

        self.config = self.config.copy(IO_PIN_ORDER_CFG=pin_file)

        info(self.run_dir)

        # Add models and custom cells
        # verilog_files.append('../../models_pack.v')
        # verilog_files.append('../../custom.v')

        # debug
        info(verilog_files)

        # Overwrite VERILOG_FILES config variable with our Verilog files
        self.config = self.config.copy(VERILOG_FILES=verilog_files)

        (final_state, steps) = super().run(initial_state, **kwargs)

        final_views_path = os.path.abspath(
            os.path.join(self.config["FABULOUS_TILE_DIR"], "macro", self.config["PDK"])
        )

        info(f"Saving final views for FABulous to {final_views_path}")

        final_state.save_snapshot(final_views_path)

        return (final_state, steps)
