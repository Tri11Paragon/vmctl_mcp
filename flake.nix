{
  description = "vmctl: humanized computer-use control of KVM/libvirt VMs for Open WebUI";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    (flake-utils.lib.eachSystem [ "x86_64-linux" ] (system:
      let
        pkgs = nixpkgs.legacyPackages.${system};
        python = pkgs.python314;

        vmctl = python.pkgs.buildPythonPackage {
          pname = "vmctl";
          version = "0.1.0";
          src = ./.;
          pyproject = true;
          build-system = [ python.pkgs.setuptools ];

          # libvirt-python is a C extension: it needs libvirt headers and
          # pkg-config to find them at build time.
          nativeBuildInputs = [ pkgs.pkg-config ];
          propagatedBuildInputs = with python.pkgs; [
            libvirt-python
            fastapi
            uvicorn
            pillow
            pydantic
            mcp
            httpx
          ];

          # The tests must not need a hypervisor: they run against fakes.
          # enabledTestPaths is the current nixpkgs API; pytestFlagsArray is
          # refused as a "broken" problem by buildPythonPackage on nixpkgs
          # unstable (mk-python-derivation.nix, meta.problems).
          nativeCheckInputs = [ python.pkgs.pytestCheckHook python.pkgs.httpx ];
          enabledTestPaths = [ "tests" ];

          pythonImportsCheck = [ "vmctl" ];

          meta = {
            description = "Humanized computer-use control of KVM/libvirt VMs";
            license = pkgs.lib.licenses.mit;
            mainProgram = "vmctl";
          };
        };
      in
      {
        packages.default = vmctl;
        packages.vmctl = vmctl;

        apps.default = {
          type = "app";
          program = "${vmctl}/bin/vmctl";
          meta.description = "Humanized computer-use control of KVM/libvirt VMs";
        };

        apps.vmctl-mcp = {
          type = "app";
          program = "${vmctl}/bin/vmctl-mcp";
          meta.description = "vmctl MCP wrapper (streamable HTTP, default :8401)";
        };

        checks.vmctl = vmctl;

        devShells.default = pkgs.mkShell {
          packages = [
            (python.withPackages (ps: with ps; [
              pytest httpx pillow fastapi uvicorn pydantic libvirt-python mcp
            ]))
            pkgs.libvirt
          ];
        };
      }))
    // {
      # NixOS module: run vmctl serve as a systemd service.
      nixosModules.default = { config, pkgs, lib, ... }:
        with lib;
        let
          cfg = config.services.vmctl;
        in
        {
          options.services.vmctl = {
            enable = mkEnableOption "vmctl computer-use server";
            package = mkOption {
              type = types.package;
              default = self.packages.${config.nixpkgs.hostPlatform.system}.default;
              description = "vmctl package to run";
            };
            libvirtUri = mkOption { type = types.str; default = "qemu:///system"; };
            tokenFile = mkOption {
              type = types.nullOr types.path;
              default = null;
              description = ''
                File containing VMCTL_TOKEN=... (one line). The bearer token
                never lives in the Nix store.
              '';
            };
            profile = mkOption {
              type = types.enum [ "human" "super-human" "instant" ];
              default = "human";
            };
            vms = mkOption {
              type = types.listOf (types.submodule {
                options = {
                  name = mkOption { type = types.str; };
                  width = mkOption { type = types.int; default = 1280; };
                  height = mkOption { type = types.int; default = 800; };
                };
              });
              default = [ ];
              description = "VMs this server may drive, with their pinned display size.";
            };
            port = mkOption { type = types.int; default = 8400; };
            host = mkOption {
              type = types.str;
              default = "127.0.0.1";
              description = ''
                Bind address. Loopback (default) = host-local only. For LAN
                access set 0.0.0.0 (all interfaces) or a specific IP, set a
                tokenFile, and consider also limiting by firewall rules.
              '';
            };
            openFirewall = mkOption {
              type = types.bool;
              default = false;
              description = ''
                Open cfg.port in networking.firewall. Only meaningful with a
                non-loopback host; requires a tokenFile for any real security.
              '';
            };
            allowProfileOverride = mkOption {
              type = types.bool;
              default = true;
              description = "Let a tool call pick a profile per request.";
            };
          };

          config = mkIf cfg.enable {
            users.groups.vmctl = { };
            users.users.vmctl = {
              isSystemUser = true;
              group = "vmctl";
              extraGroups = [ "libvirtd" ];
            };
            virtualisation.libvirtd.enable = true;

            systemd.services.vmctl = {
              description = "vmctl computer-use server";
              wantedBy = [ "multi-user.target" ];
              after = [ "libvirtd.service" "network.target" ];
              serviceConfig = {
                ExecStart = "${cfg.package}/bin/vmctl serve";
                User = "vmctl";
                Group = "vmctl";
                Environment = [
                  "VMCTL_LIBVIRT_URI=${cfg.libvirtUri}"
                  "VMCTL_PROFILE=${cfg.profile}"
                  "VMCTL_HOST=${cfg.host}"
                  "VMCTL_PORT=${toString cfg.port}"
                  "VMCTL_ALLOW_PROFILE_OVERRIDE=${if cfg.allowProfileOverride then "true" else "false"}"
                  "VMCTL_VMS=${concatStringsSep "," (map (v: "${v.name}:${toString v.width}x${toString v.height}") cfg.vms)}"
                ];
                EnvironmentFile = mkIf (cfg.tokenFile != null) [ cfg.tokenFile ];
                Restart = "on-failure";
                # Talk to libvirtd over its local socket; no network needed.
                PrivateTmp = true;
                # Hardening: the service only talks to libvirtd's socket and
                # serves HTTP; no other paths needed.
                NoNewPrivileges = true;
                ProtectSystem = "strict";
                ProtectHome = true;
                RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
              };
            };

            networking.firewall.allowedTCPPorts =
              mkIf cfg.openFirewall [ cfg.port ];
          };
        };

      overlays.default = final: prev: {
        vmctl = self.packages.${final.system}.default;
      };
    };
}
