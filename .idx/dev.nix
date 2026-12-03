{ pkgs, ... }: {
  # 2026-12-03: stable-24.05 pins node 20.18.1, but eslint-visitor-keys
  # (transitive of eslint 9) declares engines ^20.19.0 || ^22.13.0 || >=24,
  # so every `npm install` in the preview emitted EBADENGINE. 25.05 ships
  # node 22.20, inside the allowed range.
  # channel is a channel NAME (per the dev.nix reference), not a tarball URL:
  # the earlier "https://nixos.org/channels/nixpkgs-25.05/..." form doesn't
  # resolve (no nixpkgs-25.05 channel exists; release channels are nixos-*),
  # so pkgs came back empty and `pkgs.nodejs_22` failed to evaluate.
  channel = "stable-25.05";
  
  packages = [
    pkgs.nodejs_22
  ];

  env = {};
  
  idx = {
    extensions = [];

    previews = {
      enable = true;
      previews = {
        frontend = {
          # 2026-09-25 fix: the preview runner strips the `--` separator, so
          # `npm run dev -- --port 3000` became `next dev 3000` (3000 read as a
          # project directory) and the server never started. PORT env (below)
          # is honoured by next dev directly — drop the flags entirely.
          command = [ "bash" "-c" "cd hosting && npm install && PORT=3000 HOSTNAME=0.0.0.0 npm run dev" ];
          manager = "web";
          env = { PORT = "3000"; };
        };
      };
    };

    workspace = {
      onCreate = {};
      onStart = {};
    };
  };
}