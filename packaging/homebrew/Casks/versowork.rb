cask "versowork" do
  version "0.3.0"
  sha256 "c7a18b1795a791cf593e4e40ab7ec625aace233c34ce9c01906e1e61975edba8"

  url "https://github.com/mlubbad/versowork/releases/download/v#{version}/VersoWork_#{version}_aarch64.dmg"
  name "VersoWork"
  desc "Open-source model-agnostic native desktop workspace for chat, artifacts, MCP, and agentic coding"
  homepage "https://github.com/mlubbad/versowork"

  depends_on macos: ">= :monterey"
  depends_on arch: :arm64

  app "VersoWork.app"

  postflight do
    system_command "/usr/bin/xattr",
                   args: ["-cr", "#{appdir}/VersoWork.app"],
                   sudo: false
  end

  zap trash: [
    "~/Library/Application Support/dev.versowork.app",
    "~/Library/Caches/dev.versowork.app",
    "~/Library/Preferences/dev.versowork.app.plist",
  ]
end
