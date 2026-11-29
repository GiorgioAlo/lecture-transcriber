{
  description = "Trascrivi Lezioni (lecture-transcriber) — desktop GUI and CLI";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      linuxSystems = [ "x86_64-linux" "aarch64-linux" ];
      allSystems = linuxSystems ++ [ "x86_64-darwin" "aarch64-darwin" ];
      forAllSystems = nixpkgs.lib.genAttrs allSystems;
      forLinuxSystems = nixpkgs.lib.genAttrs linuxSystems;
    in
    {
      packages = forAllSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          isLinux = pkgs.stdenv.hostPlatform.isLinux;

          version =
            let
              cfg = builtins.readFile ./trascrittore/config.py;
              m = builtins.match ".*VERSION = \"([^\"]+)\".*" cfg;
            in
            if m != null then builtins.head m else "1.3.0";

          src = pkgs.lib.cleanSourceWith {
            src = ./.;
            filter = path: type:
              let
                base = builtins.baseNameOf path;
              in
              !(builtins.elem base [
                ".git"
                "cache"
                "result"
                "__pycache__"
                "dist"
                "build"
              ]);
          };

          pythonCli = pkgs.python3.withPackages (ps: with ps; [
            google-genai
            python-docx
            yt-dlp
          ]);

          pythonGui = pkgs.python3.withPackages (ps: with ps; [
            google-genai
            python-docx
            yt-dlp
            pywebview
            keyring
          ] ++ pkgs.lib.optionals isLinux [
            pygobject3
            secretstorage
          ]);

          cliPkg = pkgs.stdenvNoCC.mkDerivation {
            pname = "lecture-transcriber-cli";
            inherit version src;

            nativeBuildInputs = [ pkgs.makeWrapper ];

            installPhase = ''
              runHook preInstall
              mkdir -p $out/share/trascrivi-lezioni $out/bin
              cp -r trascrittore modelli.json $out/share/trascrivi-lezioni/

              makeWrapper ${pythonCli}/bin/python3 $out/bin/transcribe \
                --add-flags "-m trascrittore.cli" \
                --set PYTHONPATH "$out/share/trascrivi-lezioni" \
                --set TRASCRITTORE_RESOURCES "$out/share/trascrivi-lezioni" \
                --prefix PATH : "${pkgs.lib.makeBinPath [ pkgs.ffmpeg pkgs.yt-dlp ]}"
              runHook postInstall
            '';

            meta = with pkgs.lib; {
              description = "Turn lecture audio/video or links into cleaned, translated documents (CLI)";
              homepage = "https://github.com/GiorgioAlo/lecture-transcriber";
              license = licenses.mit;
              mainProgram = "transcribe";
            };
          };

          guiPkg = pkgs.stdenvNoCC.mkDerivation {
            pname = "trascrivi-lezioni";
            inherit version src;

            nativeBuildInputs = [
              pkgs.makeWrapper
            ] ++ pkgs.lib.optionals isLinux [
              pkgs.wrapGAppsHook3
              pkgs.gobject-introspection
            ];

            buildInputs = pkgs.lib.optionals isLinux [
              pkgs.gtk3
              pkgs.webkitgtk_4_1
              pkgs.glib-networking
              pkgs.libsecret
            ];

            dontWrapGApps = true;

            installPhase = ''
              runHook preInstall
              mkdir -p $out/share/trascrivi-lezioni $out/bin
              cp -r app.py trascrittore ui modelli.json $out/share/trascrivi-lezioni/

              install -Dm644 packaging/trascrivi-lezioni.desktop \
                $out/share/applications/trascrivi-lezioni.desktop
              install -Dm644 packaging/icon.png \
                $out/share/icons/hicolor/512x512/apps/trascrivi-lezioni.png

              cat > $out/bin/trascrivi-lezioni <<EOF
              #!${pkgs.bash}/bin/bash
              exec ${pythonGui}/bin/python3 "$out/share/trascrivi-lezioni/app.py" "\$@"
              EOF
              chmod +x $out/bin/trascrivi-lezioni
              ln -s trascrivi-lezioni $out/bin/lecture-transcriber
              runHook postInstall
            '';

            postFixup = ''
              wrapProgram $out/bin/trascrivi-lezioni \
                ''${gappsWrapperArgs[@]} \
                --set TRASCRITTORE_RESOURCES "$out/share/trascrivi-lezioni" \
                ${pkgs.lib.optionalString isLinux ''--set PYWEBVIEW_GUI "gtk" \''}
                --prefix PATH : "${pkgs.lib.makeBinPath (
                  [ pkgs.ffmpeg pkgs.yt-dlp ]
                  ++ pkgs.lib.optionals isLinux [ pkgs.xdg-utils ]
                )}"
            '';

            meta = with pkgs.lib; {
              description = "Turn lecture audio/video or links (YouTube/Webex) into cleaned, translated documents";
              homepage = "https://github.com/GiorgioAlo/lecture-transcriber";
              license = licenses.mit;
              mainProgram = "trascrivi-lezioni";
              platforms = platforms.linux;
            };
          };
        in
        {
          cli = cliPkg;
          default = if isLinux then guiPkg else cliPkg;
        } // pkgs.lib.optionalAttrs isLinux {
          trascrivi-lezioni = guiPkg;
          lecture-transcriber = guiPkg;
        }
      );

      apps = forAllSystems (system: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/${
            if builtins.elem system linuxSystems then "trascrivi-lezioni" else "transcribe"
          }";
          meta = self.packages.${system}.default.meta;
        };
        cli = {
          type = "app";
          program = "${self.packages.${system}.cli}/bin/transcribe";
          meta = self.packages.${system}.cli.meta;
        };
      });

      devShells = forAllSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          isLinux = pkgs.stdenv.hostPlatform.isLinux;
          pythonDev = pkgs.python3.withPackages (ps: with ps; [
            google-genai
            python-docx
            yt-dlp
            pywebview
            keyring
          ] ++ pkgs.lib.optionals isLinux [
            pygobject3
            secretstorage
          ]);
        in
        {
          default = pkgs.mkShell {
            packages = [
              pythonDev
              pkgs.ffmpeg
              pkgs.yt-dlp
            ] ++ pkgs.lib.optionals isLinux [
              pkgs.gtk3
              pkgs.webkitgtk_4_1
              pkgs.glib-networking
              pkgs.gobject-introspection
              pkgs.xdg-utils
            ];

            shellHook = pkgs.lib.optionalString isLinux ''
              export GI_TYPELIB_PATH="${pkgs.lib.makeSearchPath "lib/girepository-1.0" [
                pkgs.gtk3
                pkgs.webkitgtk_4_1
                pkgs.pango.out
                pkgs.gdk-pixbuf
                pkgs.atk
                pkgs.harfbuzz
                pkgs.libsoup_3
                pkgs.glib.out
              ]}''${GI_TYPELIB_PATH:+:$GI_TYPELIB_PATH}"
              export GIO_EXTRA_MODULES="${pkgs.glib-networking}/lib/gio/modules"
              export PYWEBVIEW_GUI="gtk"
            '';
          };
        }
      );

      checks = forLinuxSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          pythonTest = pkgs.python3.withPackages (ps: with ps; [
            google-genai
            python-docx
            yt-dlp
          ]);
        in
        {
          offline-tests = pkgs.runCommand "lecture-transcriber-tests" {
            nativeBuildInputs = [ pythonTest ];
          } ''
            cp -r ${./.} src
            chmod -R u+w src
            cd src
            PYTHONPATH=. python3 tests_offline.py
            touch $out
          '';
        }
      );
    };
}
