{
  description = "Builds the TimeCapsuleSMB device programs in a NetBSD virtual machine";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      forEachSystem =
        f:
        nixpkgs.lib.genAttrs [
          "aarch64-darwin"
          "aarch64-linux"
          "x86_64-linux"
        ] (system: f nixpkgs.legacyPackages.${system});
    in
    {
      devShells = forEachSystem (pkgs: {
        default = pkgs.mkShellNoCC {
          packages = [
            # These tools are only on the PATH of tc-vm: the project's own
            # commands must continue to use the system's ssh and Python.
            (pkgs.writeShellApplication {
              name = "tc-vm";
              runtimeInputs = with pkgs; [
                curl
                git
                openssh
                python3
                qemu
              ];
              text = ''exec python3 "$(git rev-parse --show-toplevel)/build/vm/tc_vm.py" "$@"'';
            })
          ];
        };
      });
    };
}
