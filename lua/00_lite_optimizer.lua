-- VSPhone Lite RAM & 3D Optimizer for Blox Fruits (multi-instance safe)
-- Deployed to: /sdcard/Arceus X/Autoexec/00_lite_optimizer.lua
--
-- Rules enforced for Blox Fruits stability:
-- 1. NEVER cap FPS to 12 or scan workspace:GetDescendants() before the player joins a team
--    (lp.Team ~= nil): Blox Fruits preload controllers (BoatCastleTeleportersClient, etc.) and
--    Chuoi Hub Whitelist v6.0 run frame-stepped Luau loops whose secure session expires if FPS is
--    throttled to 12 during boot (>30s -> "Secure session is invalid or expired").
-- 2. NEVER call :Destroy() on Decal, Texture, or ParticleEmitter in Workspace (Blox Fruits
--    scripts index .Texture / .BackTexture / .Particle and stall if nodes are destroyed).
--    Use .Enabled = false and .Transparency = 1 only.

local env = (type(getgenv) == "function" and getgenv()) or _G
if env.__VSPHONE_LITE_OPT_GAME == game then
    return
end
env.__VSPHONE_LITE_OPT_GAME = game

task.spawn(function()
    local BOOT_FPS = 60
    local TARGET_FPS = 12
    local VIEW_FPS = 30
    local POST_TEAM_SETTLE_SECONDS = 8
    local POST_TEAM_SCRIPT_WAIT_SECONDS = 150
    local FALLBACK_CAP_SECONDS = 600
    local REAPPLY_INTERVAL = 15
    local NO_BLACKSCREEN_REAPPLY = 5
    local FFLAG_REAPPLY_INTERVAL = 60
    local GC_INTERVAL = 90
    local NO_BLACKSCREEN_FLAG = "no_blackscreen.txt"

    -- Runtime-safe FFlags for reducing texture/UI/mesh/Luau RSS bloat on Arceus X (has_setfflag=true).
    -- Re-applied periodically because DynamicFastVariableReloader refreshes flags after startup.
    local SAFE_RUNTIME_FFLAGS = {
        { "DFIntDebugFRMQualityLevelOverride", "1" },
        { "DFFlagTextureQualityOverrideEnabled", "True" },
        { "DFIntTextureQualityOverride", "0" },
        { "DFIntRenderTextureMipBias", "4" },
        { "DFIntRenderTextureTargetPercentUsageOfRam", "2" },
        { "DFIntUITextureHighMaxTotalTextureMemoryMB", "8" },
        { "DFIntUITextureMediumMaxTotalTextureMemoryMB", "8" },
        { "DFIntUITextureLowMaxTotalTextureMemoryMB", "8" },
        { "DFIntUITextureGCFrameCount", "5" },
        { "DFFlagPerformanceControlLowPowerTextureQualityEnabled", "True" },
        { "DFIntPerformanceControlLowPowerTextureQualityPercent", "1" },
        { "DFFlagPerformanceControlCutMemoryBudgetInLowPower", "True" },
        { "DFIntPerformanceControlLowPowerMemoryBudgetPercent", "15" },
        { "DFIntRenderMeshLodMinBudgetMB", "4" },
        { "DFIntTerrainGpuMeshMemoryTargetMib", "2" },
        { "DFIntTerrain_UnpackOnDemand_MinCachedChunks", "4" },
        { "DFIntFRMParticleBudgetMaxLerp", "0" },
        { "DFIntFRMParticleBudgetMinLerp", "0" },
        { "DFIntFRMParticleTargetMaxLerp", "0" },
        { "DFIntFRMParticleTargetMinLerp", "0" },
        { "DFIntCSGLevelOfDetailSwitchingDistance", "0" },
        { "DFIntCSGLevelOfDetailSwitchingDistanceL12", "0" },
        { "DFIntLuauGcStepMul", "250" },
        { "DFIntMaxSharedStringCacheSizeBytes", "524288" },
        { "DFFlagNetworkStreamingBufferShrinkEnabled", "True" },
        { "DFIntHttpCacheCleanMaxFilesToKeep", "128" },
    }

    local function applySafeFFlags()
        if type(setfflag) ~= "function" then
            return
        end
        for _, pair in ipairs(SAFE_RUNTIME_FFLAGS) do
            pcall(setfflag, pair[1], pair[2])
        end
    end

    if not game:IsLoaded() then
        pcall(function()
            game.Loaded:Wait()
        end)
    end

    local Players = game:GetService("Players")
    local RunService = game:GetService("RunService")
    local Lighting = game:GetService("Lighting")
    local CoreGui = game:GetService("CoreGui")

    local lp = Players.LocalPlayer
    while not lp do
        task.wait(0.5)
        lp = Players.LocalPlayer
    end

    local lowFpsActive = false
    local workspaceSoftened = false
    local statusLabel = nil

    local function isBlackScreenDisabled()
        if type(isfile) ~= "function" then
            return false
        end
        local ok, exists = pcall(isfile, NO_BLACKSCREEN_FLAG)
        return ok and exists == true
    end

    local function updateStatusText()
        if not statusLabel then
            return
        end
        pcall(function()
            if lowFpsActive then
                statusLabel.Text = string.format("%s | 3D OFF | FPS %d", tostring(lp.Name), TARGET_FPS)
            else
                statusLabel.Text = string.format("%s | 3D OFF | BOOT %d FPS", tostring(lp.Name), BOOT_FPS)
            end
        end)
    end

    local function applyRenderCap()
        local noBlack = isBlackScreenDisabled()
        pcall(function()
            settings().Rendering.QualityLevel = Enum.QualityLevel.Level01
        end)
        pcall(function()
            RunService:Set3dRenderingEnabled(noBlack)
        end)
        if type(setfpscap) == "function" then
            local cap = noBlack and (lowFpsActive and VIEW_FPS or BOOT_FPS) or (lowFpsActive and TARGET_FPS or BOOT_FPS)
            pcall(setfpscap, cap)
        end
    end

    local function softenInstance(inst)
        if inst:IsA("ParticleEmitter")
            or inst:IsA("Trail")
            or inst:IsA("Smoke")
            or inst:IsA("Fire")
            or inst:IsA("Sparkles")
            or inst:IsA("Beam")
        then
            pcall(function()
                inst.Enabled = false
            end)
        elseif inst:IsA("Decal") or inst:IsA("Texture") then
            pcall(function()
                inst.Transparency = 1
            end)
        elseif inst:IsA("PostEffect") then
            pcall(function()
                inst.Enabled = false
            end)
        elseif inst:IsA("BasePart") and not inst:IsA("Terrain") then
            pcall(function()
                inst.CastShadow = false
                inst.Reflectance = 0
                if inst.Material ~= Enum.Material.SmoothPlastic then
                    inst.Material = Enum.Material.SmoothPlastic
                end
            end)
        elseif inst:IsA("Sound") then
            pcall(function()
                inst.Volume = 0
                if inst.Playing then
                    inst.Playing = false
                end
            end)
        end
    end

    local function optimizeLightingAndTerrain()
        local noBlack = isBlackScreenDisabled()
        pcall(function()
            Lighting.GlobalShadows = false
            Lighting.FogEnd = 9e9
            Lighting.Brightness = noBlack and 2 or 0
            for _, child in ipairs(Lighting:GetChildren()) do
                if child:IsA("PostEffect") or child:IsA("Atmosphere") or child:IsA("Clouds") then
                    pcall(function()
                        if child:IsA("PostEffect") then
                            child.Enabled = false
                        elseif child:IsA("Clouds") then
                            child.Enabled = false
                        elseif child:IsA("Atmosphere") then
                            child.Density = 0
                        end
                    end)
                end
            end
        end)
        pcall(function()
            local terrain = workspace:FindFirstChildOfClass("Terrain")
            if terrain then
                terrain.WaterWaveSize = 0
                terrain.WaterWaveSpeed = 0
                terrain.WaterReflectance = 0
                terrain.WaterTransparency = 0
            end
        end)
    end

    local function disableBlackOverlays(roots)
        local cam = workspace.CurrentCamera
        local vp = (cam and cam.ViewportSize) or Vector2.new(800, 400)
        if vp.X < 100 or vp.Y < 100 then
            vp = Vector2.new(800, 400)
        end
        local logLines = {}
        for _, entry in ipairs(roots) do
            local rootName, rootObj = entry[1], entry[2]
            pcall(function()
                for _, inst in ipairs(rootObj:GetDescendants()) do
                    if inst:IsA("GuiObject") and inst.Visible then
                        local sz = inst.AbsoluteSize
                        local coversScreen = (sz.X >= vp.X * 0.92) and (sz.Y >= vp.Y * 0.92)
                        if coversScreen then
                            local isDarkBg = false
                            if inst.BackgroundTransparency <= 0.15 then
                                local c = inst.BackgroundColor3
                                isDarkBg = (c.R <= 0.05 and c.G <= 0.05 and c.B <= 0.05)
                            end
                            local isDarkImg = false
                            if (inst:IsA("ImageLabel") or inst:IsA("ImageButton")) and inst.ImageTransparency <= 0.15 then
                                local ic = inst.ImageColor3
                                isDarkImg = (ic.R <= 0.05 and ic.G <= 0.05 and ic.B <= 0.05)
                            end
                            if isDarkBg or isDarkImg then
                                local allowHide = (rootName ~= "PlayerGui") or (lp.Team ~= nil)
                                local tag = allowHide and "HID" or "LOG"
                                table.insert(
                                    logLines,
                                    string.format(
                                        "%s %s:%s (%s) size=%dx%d bgT=%.2f",
                                        tag,
                                        rootName,
                                        inst:GetFullName(),
                                        inst.ClassName,
                                        math.floor(sz.X),
                                        math.floor(sz.Y),
                                        inst.BackgroundTransparency
                                    )
                                )
                                if allowHide then
                                    inst.Visible = false
                                end
                            end
                        end
                    end
                end
            end)
        end
        pcall(function()
            for _, child in ipairs(Lighting:GetChildren()) do
                if child:IsA("ColorCorrectionEffect") and child.Enabled and child.Brightness <= -0.7 then
                    table.insert(logLines, "HID Lighting:" .. child.Name .. " Brightness=" .. tostring(child.Brightness))
                    child.Enabled = false
                end
            end
        end)
        if #logLines > 0 and type(writefile) == "function" then
            pcall(writefile, "blackscreen_debug.txt", table.concat(logLines, "\n") .. "\n")
        end
    end

    local function removeBlackScreen()
        statusLabel = nil
        local roots = { { "CoreGui", CoreGui } }
        if type(gethui) == "function" then
            local okH, hui = pcall(gethui)
            if okH and hui then
                table.insert(roots, { "gethui", hui })
            end
        end
        for _, entry in ipairs(roots) do
            local parent = entry[2]
            pcall(function()
                local existing = parent:FindFirstChild("VSPhoneLiteBlackScreen")
                if existing then
                    existing:Destroy()
                end
            end)
        end
        local pgui = lp:FindFirstChild("PlayerGui")
        if pgui then
            table.insert(roots, { "PlayerGui", pgui })
        end
        disableBlackOverlays(roots)
    end

    local function ensureBlackScreen()
        if isBlackScreenDisabled() then
            removeBlackScreen()
            return
        end
        pcall(function()
            local parent = (type(gethui) == "function" and gethui()) or CoreGui
            local existing = parent:FindFirstChild("VSPhoneLiteBlackScreen")
            if existing then
                local bg = existing:FindFirstChild("Backdrop")
                if bg then
                    statusLabel = bg:FindFirstChild("StatusLabel")
                end
                updateStatusText()
                return
            end
            local gui = Instance.new("ScreenGui")
            gui.Name = "VSPhoneLiteBlackScreen"
            gui.IgnoreGuiInset = true
            gui.ResetOnSpawn = false
            gui.DisplayOrder = -50
            gui.Parent = parent

            local bg = Instance.new("Frame")
            bg.Name = "Backdrop"
            bg.Size = UDim2.new(1, 0, 1, 0)
            bg.Position = UDim2.new(0, 0, 0, 0)
            bg.BackgroundColor3 = Color3.new(0, 0, 0)
            bg.BorderSizePixel = 0
            bg.Active = false
            bg.Parent = gui

            local lbl = Instance.new("TextLabel")
            lbl.Name = "StatusLabel"
            lbl.Size = UDim2.new(1, -16, 0, 40)
            lbl.Position = UDim2.new(0, 8, 0, 8)
            lbl.BackgroundTransparency = 1
            lbl.TextColor3 = Color3.fromRGB(160, 220, 160)
            lbl.TextSize = 14
            lbl.Font = Enum.Font.Code
            lbl.TextXAlignment = Enum.TextXAlignment.Left
            lbl.Parent = bg
            statusLabel = lbl
            updateStatusText()
        end)
    end

    local function startWorkspaceSoftener()
        if workspaceSoftened then
            return
        end
        workspaceSoftened = true
        task.spawn(function()
            local ok, desc = pcall(function()
                return workspace:GetDescendants()
            end)
            if ok and type(desc) == "table" then
                for i, inst in ipairs(desc) do
                    softenInstance(inst)
                    if i % 400 == 0 then
                        task.wait()
                    end
                end
            end
        end)
        pcall(function()
            workspace.DescendantAdded:Connect(function(inst)
                softenInstance(inst)
            end)
        end)
    end

    -- Phase 1 (Boot & Whitelist): disable 3D to keep GPU/RAM free, but keep 60 FPS uncapped.
    task.wait(2)
    applySafeFFlags()
    applyRenderCap()
    optimizeLightingAndTerrain()
    ensureBlackScreen()

    -- Wait until script/player picks a team AND the hub script finishes loading
    -- (getgenv().ScriptLoaded == true), or until the fallback timeout expires.
    -- Keeping 60 FPS during post-team UI/CraftWindow init prevents 10-12 FPS throttling
    -- from pushing Kaitun past its 240s TeleportReconnect() deadline on slower CPUs.
    local bootStart = os.clock()
    local teamPickedAt = nil
    while (os.clock() - bootStart) < FALLBACK_CAP_SECONDS do
        if lp.Team ~= nil then
            if not teamPickedAt then
                teamPickedAt = os.clock()
            end
            if env.ScriptLoaded == true then
                break
            end
            if (os.clock() - teamPickedAt) >= POST_TEAM_SCRIPT_WAIT_SECONDS then
                break
            end
        end
        applyRenderCap()
        task.wait(2)
    end

    if lp.Team ~= nil then
        task.wait(POST_TEAM_SETTLE_SECONDS)
    end

    -- Phase 2 (Steady-state farming): engage 12 FPS cap and soften Workspace visual effects.
    lowFpsActive = true
    applySafeFFlags()
    applyRenderCap()
    updateStatusText()
    startWorkspaceSoftener()

    local lastFflagApply = os.clock()
    local lastGcRun = os.clock()
    while true do
        task.wait(isBlackScreenDisabled() and NO_BLACKSCREEN_REAPPLY or REAPPLY_INTERVAL)
        applyRenderCap()
        ensureBlackScreen()
        local nowClk = os.clock()
        if (nowClk - lastFflagApply) >= FFLAG_REAPPLY_INTERVAL then
            applySafeFFlags()
            lastFflagApply = nowClk
        end
        if (nowClk - lastGcRun) >= GC_INTERVAL then
            pcall(collectgarbage, "collect")
            lastGcRun = nowClk
        end
    end
end)
