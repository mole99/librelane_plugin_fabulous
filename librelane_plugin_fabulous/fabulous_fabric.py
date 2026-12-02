import os
import csv
import glob
import shutil
import pickle
import fnmatch
import pathlib
from decimal import Decimal
from typing import Callable, List, Literal, Mapping, Tuple, Union, Optional, Dict, Any
from librelane.steps import Step, OdbpyStep, OpenROADStep
from librelane.steps.step import (
    ViewsUpdate,
    MetricsUpdate,
)
from librelane.steps.common import io_layer_variables, pdn_variables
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
from librelane.common.misc import mkdirp

import fabulous.fabric_cad.gen_npnr_model as model_gen_npnr
from fabulous.fabric_generator.code_generator.code_generator_Verilog import (
    VerilogCodeGenerator,
)
from fabulous.fabric_generator.parser import parse_csv
from fabulous.fabric_generator.gen_fabric.gen_fabric import generateFabric
from fabulous.geometry_generator.geometry_gen import GeometryGenerator
from fabulous.fabric_cad.gen_bitstream_spec import generate_bitstream_spec
from fabulous.fabric_cad.timing_model.models import (
    TimingModelConfig,
    TimingModelMode,
    TimingModelTarget,
    TimingModelSynthTools,
    TimingModelStaTools,
)
from fabulous.fabric_cad.timing_model.FABulous_timing_model_interface import (
    FABulousTimingModelInterface,
)
from fabulous.fabulous_settings import init_context

__dir__ = os.path.dirname(os.path.abspath(__file__))


@Step.factory.register()
class FABulousManualIOPlacement(OpenROADStep):
    """
    Manually place I/O pins on a floor-planned ODB file using OpenROAD's built-in placer.
    """

    id = "OpenROAD.ManualIOPlacement"
    name = "Manual I/O Placement"

    config_vars = OpenROADStep.config_vars + [
        Variable(
            "FABULOUS_MANUAL_PINS",
            Dict[str, Tuple[str, Decimal, Decimal, Decimal, Decimal]],
            "Dict of pin name to [layer, x, y, width, height]",
            default={},
        ),
    ]

    def get_script_path(self):
        return os.path.join(os.path.dirname(__file__), "scripts", "manual_ioplacer.tcl")


@Step.factory.register()
class FABulousPower(OdbpyStep):

    id = "Odb.FABulousPower"
    name = "FABulous Power connections for the tiles"

    config_vars = pdn_variables

    def get_script_path(self):
        return os.path.join(os.path.dirname(__file__), "scripts", "odb_power.py")

    def get_command(self) -> List[str]:
        vdd_pins = []
        if self.config["VDD_NETS"] is None:
            vdd_pins.append("--power-names")
            vdd_pins.append(self.config["VDD_PIN"])
        else:
            for power_net in self.config["VDD_NETS"]:
                vdd_pins.append("--power-names")
                vdd_pins.append(power_net)

        gnd_pins = []
        if self.config["GND_NETS"] is None:
            gnd_pins.append("--ground-names")
            gnd_pins.append(self.config["GND_PIN"])
        else:
            for ground_net in self.config["GND_NETS"]:
                gnd_pins.append("--ground-names")
                gnd_pins.append(ground_net)

        return super().get_command() + vdd_pins + gnd_pins


@Step.factory.register()
class FABulousPins(OdbpyStep):

    id = "Odb.FABulousPins"
    name = "FABulous pin placement based on macro tiles"

    config_vars = pdn_variables

    def get_script_path(self):
        return os.path.join(os.path.dirname(__file__), "scripts", "odb_pins.py")

    def get_command(self) -> List[str]:
        return super().get_command()


DesignFormat(
    "fabulous",
    "v",
    "FABulous fabric netlist",
    alts=["FABULOUS_NETLIST"],
).register()

DesignFormat(
    "fabulous",
    "csv",
    "FABulous fabric geometry",
    alts=["FABULOUS_GEOMETRY"],
).register()

DesignFormat(
    "fabulous",
    "bin",
    "FABulous bitstream specification (binary)",
    alts=["FABULOUS_BITSTREAMSPEC_BIN"],
).register()

DesignFormat(
    "fabulous",
    "csv",
    "FABulous bitstream specification (binary)",
    alts=["FABULOUS_BITSTREAMSPEC_CSV"],
).register()

DesignFormat(
    "fabulous/.FABulous",
    "txt",
    "FABulous Programmagle Interconnect Points",
    alts=["FABULOUS_PIPS"],
    multiple=True,
).register()

DesignFormat(
    "fabulous/.FABulous",
    "txt",
    "FABulous Basic Elements",
    alts=["FABULOUS_BELS"],
).register()

DesignFormat(
    "fabulous/.FABulous",
    "v2.txt",
    "FABulous Basic Elements v2",
    alts=["FABULOUS_BELS_V2"],
).register()

DesignFormat(
    "fabulous/.FABulous",
    "v3.txt",
    "FABulous Basic Elements v3",
    alts=["FABULOUS_BELS_V3"],
    multiple=True,
).register()

DesignFormat(
    "fabulous",
    "pcf",
    "FABulous Physical Constraint File",
    alts=["FABULOUS_PCF"],
).register()

Classic = Flow.factory.get("Classic")


@Flow.factory.register()
class FABulousFabric(Classic):
    """
    A flow to implement a FABulous fabric out of individual tile macros.
    """

    Substitutions = [
        # No standard cell rows
        ("OpenROAD.CutRows", None),
        ("OpenROAD.TapEndcapInsertion", None),
        # Script to manually place individual IO pins
        # ("+OpenROAD.GlobalPlacementSkipIO", FABulousManualIOPlacement),
        # Script to place IO pins based on the tile macros
        ("+OpenROAD.GlobalPlacementSkipIO", FABulousPins),
        # No placement of standard cells
        # and no pin placement
        ("OpenROAD.GlobalPlacementSkipIO", None),
        ("OpenROAD.IOPlacement", None),
        ("Odb.CustomIOPlacement", None),
        ("Odb.ApplyDEFTemplate", None),
        ("OpenROAD.GlobalPlacement", None),
        ("Odb.ManualGlobalPlacement", None),
        ("OpenROAD.DetailedPlacement", None),
        # Disable STA
        ("OpenROAD.STA*", None),
        # Custom PDN generation script
        ("OpenROAD.GeneratePDN", FABulousPower),
        # Disable routing and antenna
        # ("OpenROAD.GlobalRouting", None),
        # ("OpenROAD.CheckAntennas*", None),
        ("OpenROAD.RepairAntennas*", None),
        ("OpenROAD.Repair*", None),
        ("OpenROAD.Resizer*", None),
        ("OpenROAD.DetailedRouting", None),
        # It seems when we have no wires,
        # OpenRCX won't write a spef file
        ("OpenROAD.RCX", None),
        # No IR drop without a spef
        ("OpenROAD.IRDropReport", None),
    ]

    config_vars = Classic.config_vars + [
        Variable(
            "FABULOUS_FABRIC_CONFIG",
            Path,
            "The fabric configuration CSV file. It includes the tile map of the fabric, the parameters, and paths to the tiles.",
        ),
        Variable(
            "FABULOUS_TILE_LIBRARY",
            Path | List[Path],
            "The path to the tile library.",
        ),
        Variable(
            "FABULOUS_TILE_SPACING",
            Optional[Decimal],
            "The spacing between tiles.",
            default=0,
        ),
        Variable(
            "FABULOUS_HALO_SPACING",
            Optional[Tuple[Decimal, Decimal, Decimal, Decimal]],
            "The spacing around the fabric. [left, bottom, right, top]",
            units="µm",
            default=[100, 100, 100, 100],
        ),
        Variable(
            "FABULOUS_SPEF_CORNERS",
            Optional[List[str]],
            "The SPEF corners to use for the tile macros.",
            default=["nom"],
        ),
        Variable(
            "FABULOUS_TIMING_MODEL",
            Optional[Literal["PHYSICAL", "STRUCTURAL"]],
            "The timing model mode for timing data.",
        ),
    ]

    def run(
        self,
        initial_state: State,
        **kwargs,
    ) -> Tuple[State, List[Step]]:
        step_list: List[Step] = []

        info(f'VERILOG_FILES: {self.config["VERILOG_FILES"]}')
        info(f'FABULOUS_FABRIC_CONFIG: {self.config["FABULOUS_FABRIC_CONFIG"]}')
        info(f'FABULOUS_TILE_LIBRARY: {self.config["FABULOUS_TILE_LIBRARY"]}')

        assert os.path.isfile(self.config["FABULOUS_FABRIC_CONFIG"])

        if type(self.config["FABULOUS_TILE_LIBRARY"]) is Path:
            self.config = self.config.copy(
                FABULOUS_TILE_LIBRARY=[self.config["FABULOUS_TILE_LIBRARY"]]
            )

        for tile_library_path in self.config["FABULOUS_TILE_LIBRARY"]:
            assert os.path.isdir(tile_library_path)

        verilog_files = self.config["VERILOG_FILES"]

        # Unfortunately necessary
        os.environ["FAB_PROJ_DIR"] = "."

        init_context(api_mode=True)

        self.writer = VerilogCodeGenerator()
        self.fabric = parse_csv.parseFabricCSV(
            pathlib.Path(self.config["FABULOUS_FABRIC_CONFIG"])
        )
        self.fabric.name = self.config["DESIGN_NAME"]

        tileByFabric = list(self.fabric.tileDic.keys())
        superTileByFabric = list(self.fabric.superTileDic.keys())
        allTile = list(set(tileByFabric + superTileByFabric))

        info(f"Tiles used by fabric: {allTile}")

        self.writer.outFileName = pathlib.Path(
            os.path.join(self.run_dir, f"{self.fabric.name}.v")
        )
        generateFabric(self.writer, self.fabric)

        initial_state = State(
            copying=initial_state,
            overrides={"FABULOUS_NETLIST": Path(self.writer.outFileName)},
        )

        self.geometryGenerator = GeometryGenerator(self.fabric)
        self.geometryGenerator.generateGeometry()
        self.geometryGenerator.saveToCSV(
            pathlib.Path(os.path.join(self.run_dir, f"geometry.csv"))
        )

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_GEOMETRY": Path(os.path.join(self.run_dir, f"geometry.csv"))
            },
        )

        # Export bitstream spec
        specObject = generate_bitstream_spec(self.fabric)
        with open(os.path.join(self.run_dir, f"bitStreamSpec.bin"), "wb") as outFile:
            pickle.dump(specObject, outFile)

        with open(os.path.join(self.run_dir, f"bitStreamSpec.csv"), "w") as f:
            w = csv.writer(f)
            for key1 in specObject["TileSpecs"]:
                w.writerow([key1])
                for key2, val in specObject["TileSpecs"][key1].items():
                    w.writerow([key2, val])

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_BITSTREAMSPEC_BIN": Path(
                    os.path.join(self.run_dir, f"bitStreamSpec.bin")
                )
            },
        )

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_BITSTREAMSPEC_CSV": Path(
                    os.path.join(self.run_dir, f"bitStreamSpec.csv")
                )
            },
        )

        # Export nextpnr model
        pip_str, bel_str, bel_v2_str, bel_v3_str, constrain_str = model_gen_npnr.genNextpnrModel(self.fabric)
        with open(os.path.join(self.run_dir, f"pips.txt"), "w") as f:
            f.write(pip_str)

        with open(os.path.join(self.run_dir, f"bel.txt"), "w") as f:
            f.write(bel_str)

        with open(os.path.join(self.run_dir, f"bel.v2.txt"), "w") as f:
            f.write(bel_v2_str)

        with open(os.path.join(self.run_dir, f"bel.v3.txt"), "w") as f:
            f.write(bel_v3_str)

        with open(os.path.join(self.run_dir, f"template.pcf"), "w") as f:
            f.write(constrain_str)

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_PIPS": initial_state.get("FABULOUS_PIPS", [])
                + [Path(os.path.join(self.run_dir, f"pips.txt"))]
            },
        )

        initial_state = State(
            copying=initial_state,
            overrides={"FABULOUS_BELS": Path(os.path.join(self.run_dir, f"bel.txt"))},
        )

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_BELS_V2": Path(os.path.join(self.run_dir, f"bel.v2.txt"))
            },
        )

        initial_state = State(
            copying=initial_state,
            overrides={
                "FABULOUS_PCF": Path(os.path.join(self.run_dir, f"template.pcf"))
            },
        )

        # Get the fabric Verilog file
        verilog_files.append(os.path.join(self.run_dir, f"{self.fabric.name}.v"))

        tiles = []
        for row in self.fabric.tile:
            for tile in row:
                if tile != None and not tile.name in tiles:
                    tiles.append(tile.name)

        info(f"Discovered tiles in tile map: {tiles}")

        flat = False

        # Extract subtiles from supertiles
        supertiles = {}
        for supertile_name, supertile in self.fabric.superTileDic.items():
            supertiles[supertile_name] = []
            for tile in supertile.tiles:
                supertiles[supertile_name].append(tile.name)

        info(f"supertiles: {supertiles}")

        def get_tile_library(tile_libraries, tile):
            for tile_library in tile_libraries:
                if (pathlib.Path(tile_library) / tile).is_dir():
                    return tile_library
            assert 0, f"Could not find {tile} in any of the tile libraries!"

        if flat:
            # Find tile sources
            for tile in tiles:
                info(f"Appending sources for {tile}")
                tile_library = get_tile_library(
                    self.config["FABULOUS_TILE_LIBRARY"], tile
                )
                tile_path = pathlib.Path(tile_library) / tile

                if tile_path.is_dir():
                    tile_sources = tile_path.glob("*.v")

                    for source in tile_sources:
                        info(f"- {source}")

                        verilog_files.append(str(source))
                else:
                    if tile_path.exists():
                        raise FlowError(f"Error: {tile_path} is not a directory")
                    else:
                        raise FlowError(f"Error: {tile_path} does not exist")
        else:

            # Create macro configurations
            macros = {}

            for macro_name in tiles:
                for supertile_name, supertile in self.fabric.superTileDic.items():
                    subtiles = [tile.name for tile in supertile.tiles]

                    # Get the anchor of the supertile (bottom left)
                    anchor = supertile.tileMap[-1][0]

                    if macro_name in subtiles:
                        if macro_name == anchor.name:
                            macro_name = supertile_name
                        else:
                            macro_name = None

                if macro_name == None:
                    continue

                tile_library = get_tile_library(
                    self.config["FABULOUS_TILE_LIBRARY"], macro_name
                )

                macros[macro_name] = {
                    "gds": [
                        os.path.join(
                            tile_library,
                            macro_name,
                            "macro",
                            self.config["PDK"],
                            "gds",
                            f"{macro_name}.gds",
                        )
                    ],
                    "lef": [
                        os.path.join(
                            tile_library,
                            macro_name,
                            "macro",
                            self.config["PDK"],
                            "lef",
                            f"{macro_name}.lef",
                        )
                    ],
                    "nl": [
                        os.path.join(
                            tile_library,
                            macro_name,
                            "macro",
                            self.config["PDK"],
                            "nl",
                            f"{macro_name}.nl.v",
                        )
                    ],
                    "spef": {},
                    "instances": {},
                }

                for corner in self.config["FABULOUS_SPEF_CORNERS"]:
                    macros[macro_name]["spef"][f"{corner}_*"] = [
                        os.path.join(
                            tile_library,
                            macro_name,
                            "macro",
                            self.config["PDK"],
                            "spef",
                            corner,
                            f"{macro_name}.{corner}.spef",
                        )
                    ]

            # Tile Placement
            TILE_SPACING = self.config["FABULOUS_TILE_SPACING"]
            HALO_SPACING = self.config["FABULOUS_HALO_SPACING"]
            (halo_left, halo_bottom, halo_right, halo_top) = (
                HALO_SPACING[0],
                HALO_SPACING[1],
                HALO_SPACING[2],
                HALO_SPACING[3],
            )

            # Get the tile sizes from the LEF
            tile_sizes = {}
            for macro_name, values in macros.items():
                lef_file = values["lef"][0]
                # Parse LEF size such as: "  SIZE 68.640 BY 219.240 ;"
                with open(lef_file, "r") as f:
                    while line := f.readline():
                        #   SIZE 784.48 BY 64.36 ;
                        if "SIZE" in line:
                            parts = line.strip().split(" ")
                            tile_width, tile_height = (
                                Decimal(parts[1]),
                                Decimal(parts[3]),
                            )

                # Is it a supertile?
                if macro_name in self.fabric.superTileDic:
                    supertile = self.fabric.superTileDic[macro_name]
                    subtiles = [tile.name for tile in supertile.tiles]

                    num_tiles_y = len(supertile.tileMap)
                    num_tiles_x = len(supertile.tileMap[0])

                    for tile in subtiles:
                        tile_name = tile
                        tile_sizes[tile_name] = (
                            tile_width / num_tiles_x,
                            tile_height / num_tiles_y,
                        )
                else:
                    tile_name = macro_name
                    tile_sizes[tile_name] = (tile_width, tile_height)

            info(f"Tile sizes: {tile_sizes}")

            # Calculate width and height of the fabric
            # from the sizes of the individual tiles

            FABRIC_NUM_TILES_X = self.fabric.numberOfColumns
            FABRIC_NUM_TILES_Y = self.fabric.numberOfRows

            # FABRIC_WIDTH
            FABRIC_WIDTH = halo_left + halo_right

            for i in range(FABRIC_NUM_TILES_X):
                # Find a non-NULL tile
                for row in self.fabric.tile:
                    if row[i] != None:
                        # Append tile width
                        FABRIC_WIDTH += tile_sizes[row[i].name][0] + TILE_SPACING
                        break

            FABRIC_WIDTH -= TILE_SPACING
            info(f"FABRIC_WIDTH: {FABRIC_WIDTH}")

            # FABRIC_HEIGHT
            FABRIC_HEIGHT = halo_bottom + halo_top

            for i in range(FABRIC_NUM_TILES_Y):
                # Find a non-NULL tile
                for tile in self.fabric.tile[i]:
                    if tile != None:
                        # Append tile height
                        FABRIC_HEIGHT += tile_sizes[tile.name][1] + TILE_SPACING
                        break

            FABRIC_HEIGHT -= TILE_SPACING
            info(f"FABRIC_HEIGHT: {FABRIC_HEIGHT}")

            # Calculate the height of each row
            row_heights = []
            for i in range(FABRIC_NUM_TILES_Y):
                # Find a non-NULL tile
                for tile in self.fabric.tile[i]:
                    if tile != None:
                        # Append tile height
                        row_heights.append(tile_sizes[tile.name][1])
                        break
            info(f"row_heights: {row_heights}")
            assert len(row_heights) == FABRIC_NUM_TILES_Y

            # Calculate the width of each column
            column_widths = []
            for i in range(FABRIC_NUM_TILES_X):
                # Find a non-NULL tile
                for row in self.fabric.tile:
                    if row[i] != None:
                        # Append tile width
                        column_widths.append(tile_sizes[row[i].name][0])
                        break
            info(f"column_widths: {column_widths}")
            assert len(column_widths) == FABRIC_NUM_TILES_X

            # Place macros
            cur_y = 0
            for y, row in enumerate(reversed(self.fabric.tile)):
                cur_x = 0
                flipped_y = FABRIC_NUM_TILES_Y - 1 - y

                for x, tile in enumerate(row):
                    if tile == None:
                        tile_name = None
                    else:
                        tile_name = tile.name

                    prefix = f"Tile_X{x}Y{flipped_y}_"

                    for supertile_name, supertile in self.fabric.superTileDic.items():

                        subtiles = [tile.name for tile in supertile.tiles]

                        # Get the anchor of the supertile (bottom left)
                        anchor = supertile.tileMap[-1][0]

                        if tile_name in subtiles:
                            if tile_name == anchor.name:
                                tile_name = supertile_name

                                # While the physical anchor is at the bottom left,
                                # the anchor in FABulous is at the top left
                                prefix = (
                                    f"Tile_X{x}Y{flipped_y-(len(supertile.tileMap)-1)}_"
                                )
                            else:
                                tile_name = None

                    if tile_name == None:
                        info(f"Skipping {tile_name}")
                    else:
                        if not tile_name in macros:
                            err(f"Could not find {tile_name} in macros")

                        macros[tile_name]["instances"][f"{prefix}{tile_name}"] = {
                            "location": [
                                halo_left + cur_x,
                                halo_bottom
                                + cur_y,  # (TILE_HEIGHT + TILE_SPACING) * (FABRIC_NUM_TILES_Y-1-y)
                            ],
                            "orientation": "N",
                        }

                    cur_x += column_widths[x]

                cur_y += row_heights[flipped_y]

            # Set DIE_AREA and FP_SIZING
            self.config = self.config.copy(DIE_AREA=[0, 0, FABRIC_WIDTH, FABRIC_HEIGHT])
            self.config = self.config.copy(FP_SIZING="absolute")

            info(f'Setting DIE_AREA to {self.config["DIE_AREA"]}')
            info(f'Setting FP_SIZING to {self.config["FP_SIZING"]}')

            # Set MACROS
            self.config = self.config.copy(MACROS=macros)

            info(f'Setting MACROS to {self.config["MACROS"]}')

        info(verilog_files)

        # Overwrite VERILOG_FILES config variable with our Verilog files
        self.config = self.config.copy(VERILOG_FILES=verilog_files)

        info(f'Setting VERILOG_FILES to {self.config["VERILOG_FILES"]}')

        print(f"Final config: {self.config}")

        (final_state, steps) = super().run(initial_state, **kwargs)

        # Exit early
        if self.config["FABULOUS_TIMING_MODEL"] is None:
            return (final_state, steps)

        print(f"Fabric done! Generating timing model...")

        print(f"{self.config['PDK']}")
        print(f"{self.config['PDK_ROOT']}")

        pdk = self.config["PDK"]
        pdk_root = Path(os.path.join(self.config["PDK_ROOT"], self.config["PDK"]))

        min_buf_cell_and_ports = self.config["SYNTH_BUFFER_CELL"].replace("/", " ")

        techmap_files = []

        if self.config["SYNTH_LATCH_MAP"]:
            techmap_files.append(str(self.config["SYNTH_LATCH_MAP"]))
        # if self.config['SYNTH_MUX4_MAP']:
        #    techmap_files.append(str(self.config['SYNTH_MUX4_MAP']))
        # if self.config['SYNTH_MUX_MAP']:
        #    techmap_files.append(str(self.config['SYNTH_MUX_MAP']))
        if self.config["SYNTH_TRISTATE_MAP"]:
            techmap_files.append(str(self.config["SYNTH_TRISTATE_MAP"]))

        primitives_rtl = [
            os.path.join(
                self.config["FABULOUS_TILE_LIBRARY"][0], "../../models_pack.v"
            ),
            os.path.join(self.config["FABULOUS_TILE_LIBRARY"][0], "../../custom.v"),
        ]

        # Copy the primitives from the tile libraries
        for tile_library in self.config["FABULOUS_TILE_LIBRARY"]:
            primitives_rtl.extend(
                glob.glob(
                    os.path.join(
                        tile_library,
                        "../../primitives/*/fabulous/*.v",
                    )
                )
            )

        for corner in self.config["STA_CORNERS"]:
            info(f"Generating the timing model for: {corner}")

            interconnect_corner = corner.split("_")[0]

            selected_liberty_files = None

            # Find the liberty files for the corner
            for corner_pattern, liberty_files in self.config.get(
                "LIB", self.config.get("CELL_LIBS", (None, None))
            ).items():
                if fnmatch.fnmatch(corner, corner_pattern):
                    info(f"Matched {corner_pattern} with {corner} corner.")
                    selected_liberty_files = liberty_files

            if selected_liberty_files == None:
                raise FlowError(
                    f"Error: Could not find liberty files for {corner} corner!"
                )

            custom_per_tile_source_files = {}

            # Copy over the nl netlists
            for macro_name, config in macros.items():
                custom_per_tile_source_files[macro_name] = {}

                tile_library = get_tile_library(
                    self.config["FABULOUS_TILE_LIBRARY"], macro_name
                )

                # Add the NL
                custom_per_tile_source_files[macro_name]["netlist_file"] = config["nl"][
                    0
                ]

                # Add the SPEF
                tile_spef_origin = os.path.join(
                    tile_library,
                    macro_name,
                    "macro",
                    self.config["PDK"],
                    "spef",
                    interconnect_corner,
                    f"{macro_name}.{interconnect_corner}.spef",
                )

                custom_per_tile_source_files[macro_name]["rc_file"] = tile_spef_origin

                # Add the RTL
                custom_per_tile_source_files[macro_name]["rtl_files"] = []
                tile_rtl = os.path.join(
                    tile_library,
                    macro_name,
                    f"{macro_name}.v",
                )

                custom_per_tile_source_files[macro_name]["rtl_files"].append(tile_rtl)

                if macro_name in supertiles:
                    subtile_rtls = glob.glob(
                        os.path.join(
                            tile_library,
                            macro_name,
                            f"{macro_name}_*",
                            f"{macro_name}_*.v",
                        )
                    )

                    for subtile_rtl in subtile_rtls:
                        custom_per_tile_source_files[macro_name]["rtl_files"].append(
                            subtile_rtl
                        )

                else:
                    switch_matrix_rtl = os.path.join(
                        tile_library,
                        macro_name,
                        f"{macro_name}_switch_matrix.v",
                    )
                    if os.path.isfile(switch_matrix_rtl):
                        custom_per_tile_source_files[macro_name]["rtl_files"].append(
                            switch_matrix_rtl
                        )

                    config_mem_rtl = os.path.join(
                        tile_library,
                        macro_name,
                        f"{macro_name}_ConfigMem.v",
                    )
                    if os.path.isfile(config_mem_rtl):
                        custom_per_tile_source_files[macro_name]["rtl_files"].append(
                            config_mem_rtl
                        )

                custom_per_tile_source_files[macro_name]["rtl_files"].extend(
                    primitives_rtl
                )

            info(f"custom_per_tile_source_files: {custom_per_tile_source_files}")

            mode = TimingModelMode[
                self.config["FABULOUS_TIMING_MODEL"]
            ]  # STRUCTURAL or PHYSICAL
            debug = True
            synth_executable = "yosys"
            sta_executable = "sta"

            iconfig = TimingModelConfig(
                project_dir=self.run_dir,
                liberty_files=[str(p) for p in selected_liberty_files],
                techmap_files=techmap_files,
                min_buf_cell_and_ports=min_buf_cell_and_ports,
                synth_executable=synth_executable,
                synth_program=TimingModelSynthTools.YOSYS,
                sta_executable=sta_executable,
                sta_program=TimingModelStaTools.OPENSTA,
                mode=TimingModelMode(mode),
                debug=debug,
                custom_per_tile_source_files=custom_per_tile_source_files,
            )

            target = TimingModelTarget.BOTH
            # target = TimingModelTarget(target)
            ftmi = FABulousTimingModelInterface(config=iconfig, fabric=self.fabric)

            # Generate the timing data for PIPs and BELs
            pip_str, _, _, bel_v3_str, _ = model_gen_npnr.genNextpnrModel(self.fabric, delay_model=ftmi, target=target)
            
            Path(os.path.join(self.run_dir, f"pips.{corner}.txt")).write_text(pip_str, encoding="utf-8")
            Path(os.path.join(self.run_dir, f"bel.{corner}.v3.txt")).write_text(bel_v3_str, encoding="utf-8")

            # Unfortunately, this is already too late...
            final_state = State(
                copying=final_state,
                overrides={
                    "FABULOUS_PIPS": final_state.get("FABULOUS_PIPS", [])
                    + [Path(os.path.join(self.run_dir, f"pips.{corner}.txt"))],
                    "FABULOUS_BELS_V3": final_state.get("FABULOUS_BELS_V3", [])
                    + [Path(os.path.join(self.run_dir, f"bel.{corner}.v3.txt"))],
                },
            )

            # We need to copy these files manually
            shutil.copyfile(
                Path(os.path.join(self.run_dir, f"pips.{corner}.txt")),
                Path(
                    os.path.join(
                        self.run_dir, f"final/fabulous/.FABulous/pips.{corner}.txt"
                    )
                ),
            )
            shutil.copyfile(
                Path(os.path.join(self.run_dir, f"bel.{corner}.v3.txt")),
                Path(
                    os.path.join(
                        self.run_dir, f"final/fabulous/.FABulous/bel.{corner}.v3.txt"
                    )
                ),
            )

        return (final_state, steps)
