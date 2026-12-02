{
  fetchFromGitHub,
  buildPythonPackage,
  setuptools,
  setuptools-scm,
  python-dotenv,
  loguru,
  requests,
  cmd2,
  bitarray,
  pydantic,
  pydantic-settings,
  packaging,
  typer,
  gnureadline,
  FABulous-bit-gen,
  pyyaml,
  click,
  numpy,
  dill,
  pymoo,
  networkx,
  pick,
  sdf-timing,
  jinja2,
  uv,
  version ? "2.3.1",
  rev ? "v2.3.1",
  sha256 ? "sha256-k8a6k4r72UvHVxlxRGsJTQY8XYTKmB4e6fsfI8XpE3M=",
}:
let

  self = buildPythonPackage {
    pname = "FABulous";
    format = "pyproject";
    inherit version;

    src = fetchFromGitHub {
      owner = "FPGA-Research";
      repo = "FABulous";
      rev = if rev == null then version else rev;
      inherit sha256;
    };

    build-system = [
      setuptools
      setuptools-scm
    ];

    patches = [
      #./patches/fabulous/fix_supertile_framedata_o.patch
      ./patches/fabulous/ignore_destination.patch
      ./patches/fabulous/keep_tiles.patch
      ./patches/fabulous/emulation_rows.patch
      ./patches/fabulous/dont_sort_ports.patch
    ];

    dependencies = [
      python-dotenv
      loguru
      requests
      cmd2
      bitarray
      pydantic
      pydantic-settings
      packaging
      typer
      gnureadline
      FABulous-bit-gen
      pyyaml
      click
      numpy
      dill
      pymoo
      networkx
      pick
      sdf-timing
      setuptools
      jinja2
      uv
    ];

    pythonRelaxDeps = [
      "cmd2"
      "pydantic"
      "pydantic-settings"
      "typer"
      "packaging"
      "numpy"
      "networkx"
      "uv"
    ];

    # Remove the executables as they make problems with Nix?
    postPatch = ''
      substituteInPlace pyproject.toml \
        --replace-fail "FABulous = \"fabulous.fabulous:main\"" "" \
        --replace-fail "fabulous = \"fabulous.fabulous:main\"" ""

      substituteInPlace pyproject.toml \
        --replace-fail "\"librelane>=3.1.0.dev8\"," "" \
        --replace-fail "\"ciel>=3.0.0\"," "" \
        --replace-fail "\"go-task-bin>=3.40.0\"," "" \
        --replace-fail "\"setuptools>=83.0.0\"" "\"setuptools>=64\"" \
        --replace-fail "bitarray>=3.10.0" "setuptools>=3.7.1"
      
      substituteInPlace pyproject.toml \
        --replace-fail "build_py = \"build_hooks.BuildPyWithFabulousNix\"" ""
    '';

  };
in
self
