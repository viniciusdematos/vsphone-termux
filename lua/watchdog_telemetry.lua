-- VSPhone Watchdog Telemetry (read-only Blox Fruits progress reporter for Arceus X)
-- Deployed to: /sdcard/Arceus X/Autoexec/00_watchdog_telemetry.lua
-- Writes JSON snapshot to Workspace: /sdcard/Arceus X/Workspace/watchdog_telemetry.json
-- Does not modify game objects, graphics, FPS, or input; never blocks Autoexec startup.

local env = (type(getgenv) == "function" and getgenv()) or _G
if env.__VSPHONE_WATCHDOG_GAME == game then
    return
end
env.__VSPHONE_WATCHDOG_GAME = game

task.spawn(function()
    local SCHEMA_VERSION = 1
    local OUTPUT_FILE = "watchdog_telemetry.json"
    local FAST_INTERVAL = 10
    local INVENTORY_INTERVAL = 30
    local INVENTORY_BACKOFF_INTERVAL = 120

    if type(writefile) ~= "function" then
        return
    end

    if not game:IsLoaded() then
        pcall(function()
            game.Loaded:Wait()
        end)
    end

    local Players = game:GetService("Players")
    local ReplicatedStorage = game:GetService("ReplicatedStorage")
    local HttpService = game:GetService("HttpService")
    local GuiService = game:GetService("GuiService")
    local CoreGui = game:GetService("CoreGui")
    local Stats = game:GetService("Stats")

    local lp = Players.LocalPlayer
    while not lp do
        task.wait(0.5)
        lp = Players.LocalPlayer
    end

    local safeUser = string.lower(string.gsub(tostring(lp.Name or "unknown"), "[^%w_.-]", "_"))
    local USER_OUTPUT_FILE = "watchdog_telemetry_" .. safeUser .. ".json"
    local runtimeHwid = nil
    if type(gethwid) == "function" then
        local okH, hw = pcall(gethwid)
        if okH and type(hw) == "string" and hw ~= "" then
            runtimeHwid = hw
        end
    end

    -- Respect boot/preload window before reading DataModel services.
    task.wait(2)

    local lastErrorMsg = nil
    local lastErrorAt = nil
    local recentNotifications = {}
    local MAX_NOTIFICATIONS = 20

    local function pushNotification(rawText)
        if type(rawText) ~= "string" then
            return
        end
        -- Remove apenas tags RichText conhecidas sem apagar nomes entre <...> do Blox Fruits
        local clean = rawText
        clean = string.gsub(clean, "</?[fF][oO][nN][tT][^>]*>", "")
        clean = string.gsub(clean, "</?[sS][tT][rR][oO][kK][eE][^>]*>", "")
        clean = string.gsub(clean, "</?[bBiIuUsS]>", "")
        clean = string.gsub(clean, "<[bB][rR]%s*/?>", " ")
        clean = (string.gsub(clean, "^%s*(.-)%s*$", "%1"))
        if #clean < 3 then
            return
        end
        clean = string.sub(clean, 1, 180)
        local last = recentNotifications[#recentNotifications]
        local nowTs = os.time()
        if last and last.text == clean and (nowTs - (last.ts or 0)) <= 3 then
            return
        end
        table.insert(recentNotifications, { ts = nowTs, text = clean })
        while #recentNotifications > MAX_NOTIFICATIONS do
            table.remove(recentNotifications, 1)
        end
    end

    local function attachNotificationsWatcher()
        pcall(function()
            local pgui = lp:FindFirstChild("PlayerGui") or lp:WaitForChild("PlayerGui", 10)
            if not pgui then
                return
            end
            local function hookContainer(container)
                if not container then
                    return
                end
                container.DescendantAdded:Connect(function(desc)
                    if desc:IsA("TextLabel") or desc:IsA("TextButton") then
                        task.defer(function()
                            local okT, txt = pcall(function() return desc.Text end)
                            if okT and type(txt) == "string" and #txt >= 3 then
                                pushNotification(txt)
                            end
                        end)
                    end
                end)
            end
            local notif = pgui:FindFirstChild("Notifications")
            if notif then
                hookContainer(notif)
            else
                pgui.ChildAdded:Connect(function(ch)
                    if ch.Name == "Notifications" then
                        hookContainer(ch)
                    end
                end)
            end
        end)
    end
    attachNotificationsWatcher()

    pcall(function()
        GuiService.ErrorMessageChanged:Connect(function()
            local ok, msg = pcall(function()
                return GuiService:GetErrorMessage()
            end)
            if ok and type(msg) == "string" and msg ~= "" then
                lastErrorMsg = msg
                lastErrorAt = os.time()
            end
        end)
    end)

    local function sanitizeScalar(v)
        local t = type(v)
        if t == "number" then
            if v ~= v or v == math.huge or v == -math.huge then
                return nil
            end
            return v
        elseif t == "string" or t == "boolean" then
            return v
        end
        return nil
    end

    local function readValueChildren(container)
        local out = {}
        if not container then
            return out
        end
        local ok, children = pcall(function()
            return container:GetChildren()
        end)
        if not ok or type(children) ~= "table" then
            return out
        end
        for _, child in ipairs(children) do
            if child:IsA("ValueBase") then
                local val = sanitizeScalar(child.Value)
                if val ~= nil then
                    out[child.Name] = val
                end
            end
        end
        return out
    end

    local function readNestedStats(dataFolder)
        local statsOut = {}
        if not dataFolder then
            return statsOut
        end
        local statsFolder = dataFolder:FindFirstChild("Stats")
        if not statsFolder then
            return statsOut
        end
        local ok, children = pcall(function()
            return statsFolder:GetChildren()
        end)
        if not ok or type(children) ~= "table" then
            return statsOut
        end
        for _, child in ipairs(children) do
            if child:IsA("ValueBase") then
                local val = sanitizeScalar(child.Value)
                if val ~= nil then
                    statsOut[child.Name] = val
                end
            else
                local sub = readValueChildren(child)
                if next(sub) ~= nil then
                    statsOut[child.Name] = sub
                end
            end
        end
        return statsOut
    end

    local function readTools()
        local toolsOut = {}
        local function scanContainer(container, location)
            if not container then
                return
            end
            local ok, children = pcall(function()
                return container:GetChildren()
            end)
            if not ok or type(children) ~= "table" then
                return
            end
            for _, child in ipairs(children) do
                if child:IsA("Tool") then
                    local vals = readValueChildren(child)
                    -- Also inspect direct Folder children inside a Tool (some skills/mastery values).
                    local okSub, subChildren = pcall(function()
                        return child:GetChildren()
                    end)
                    if okSub and type(subChildren) == "table" then
                        for _, sub in ipairs(subChildren) do
                            if sub:IsA("Folder") then
                                for k, v in pairs(readValueChildren(sub)) do
                                    vals[sub.Name .. "." .. k] = v
                                end
                            end
                        end
                    end
                    toolsOut[child.Name] = {
                        tooltip = sanitizeScalar(child.ToolTip) or "",
                        location = location,
                        values = vals,
                    }
                end
            end
        end

        scanContainer(lp:FindFirstChild("Backpack"), "Backpack")
        scanContainer(lp.Character, "Character")
        return toolsOut
    end

    local function readCharacterPos()
        local char = lp.Character
        if not char then
            return nil
        end
        local hrp = char:FindFirstChild("HumanoidRootPart")
        if not hrp or not hrp:IsA("BasePart") then
            return nil
        end
        local pos = hrp.Position
        local x, y, z = sanitizeScalar(pos.X), sanitizeScalar(pos.Y), sanitizeScalar(pos.Z)
        if x == nil or y == nil or z == nil then
            return nil
        end
        return {
            x = math.floor(x * 10 + 0.5) / 10,
            y = math.floor(y * 10 + 0.5) / 10,
            z = math.floor(z * 10 + 0.5) / 10,
        }
    end

    local function emptyInventory()
        return {
            fruits = {},
            swords = {},
            guns = {},
            wear = {},
            materials = {},
            other = {},
        }
    end

    local WARDROBE_TYPE_PATTERNS = {
        "wardrobe", "skin", "cosmetic", "chromatic", "aura", "haki",
        "emote", "title", "boat", "outfit", "vanity", "clothing",
        "avatar", "decal", "banner", "trail", "effect", "scroll",
        "enchant", "recipe", "potion", "consumable", "gamepass",
        "bundle", "crate", "box", "color", "colour",
    }

    local WARDROBE_EXACT_NAMES = {
        ["pure red"] = true, ["snow white"] = true, ["winter sky"] = true,
        ["rainbow savior"] = true, ["summer sky"] = true, ["orange soda"] = true,
        ["yellow sunshine"] = true, ["green lizard"] = true, ["blue jeans"] = true,
        ["plump purple"] = true, ["hot pink"] = true, ["fiery rose"] = true,
        ["absolute zero"] = true, ["heat wave"] = true, ["slimy green"] = true,
        ["bright yellow"] = true, ["pink pig"] = true, ["red head"] = true,
        ["light pink"] = true, ["pure gold"] = true,
        ["crimson kitsune"] = true, ["galaxy empyrean kitsune"] = true,
        ["galaxy empyrean"] = true, ["ember dragon"] = true,
        ["eclipse"] = true, ["parrot eagle"] = true,
        ["arcsteel magnet"] = true, ["runic fiend"] = true,
    }

    local function hasWardrobePattern(str)
        if type(str) ~= "string" or str == "" then
            return false
        end
        local low = string.lower(str)
        for _, pat in ipairs(WARDROBE_TYPE_PATTERNS) do
            if string.find(low, pat, 1, true) then
                return true
            end
        end
        return false
    end

    local function isWardrobeOrCosmetic(item, rawType, name)
        if hasWardrobePattern(rawType) then
            return true
        end
        if type(item) == "table" then
            local boolFlags = {
                "IsSkin", "isSkin", "Wardrobe", "wardrobe", "IsWardrobe", "isWardrobe",
                "InWardrobe", "Cosmetic", "cosmetic", "IsCosmetic", "isCosmetic",
                "Chromatic", "chromatic", "IsChromatic", "isChromatic",
                "IsAura", "IsHaki", "IsVanity",
            }
            for _, fk in ipairs(boolFlags) do
                if rawget(item, fk) == true then
                    return true
                end
            end
            local linkFields = {
                "SkinName", "skinName", "SkinId", "skinId",
                "BaseFruit", "baseFruit", "SkinFor", "skinFor",
                "AuraColor", "auraColor", "HakiColor", "hakiColor",
            }
            for _, lk in ipairs(linkFields) do
                if rawget(item, lk) ~= nil then
                    return true
                end
            end
            local metaFields = {
                "Category", "category", "SubType", "subType",
                "Slot", "slot", "Tab", "tab", "InventoryTab", "Group",
            }
            for _, mk in ipairs(metaFields) do
                local mv = rawget(item, mk)
                if type(mv) == "string" and hasWardrobePattern(mv) then
                    return true
                end
            end
        end
        if type(name) == "string" and name ~= "" then
            local lowName = string.lower((string.gsub(name, "^%s*(.-)%s*$", "%1")))
            if WARDROBE_EXACT_NAMES[lowName] then
                return true
            end
            if string.find(lowName, " skin", 1, true)
                or string.find(lowName, "skin ", 1, true)
                or string.find(lowName, "wardrobe", 1, true)
                or string.find(lowName, "chromatic", 1, true)
                or string.find(lowName, "aura color", 1, true)
                or string.find(lowName, "haki color", 1, true)
                or string.find(lowName, "boat skin", 1, true)
                or string.find(lowName, "cosmetic", 1, true)
            then
                return true
            end
        end
        return false
    end

    local function classifyType(rawType)
        local t = string.lower((string.gsub(tostring(rawType or ""), "^%s*(.-)%s*$", "%1")))
        if hasWardrobePattern(t) then
            return nil
        end
        if t == "blox fruit" or t == "bloxfruit" or t == "blox fruits" or t == "fruit" or t == "fruits" then
            return "fruits"
        elseif t == "sword" or t == "swords" then
            return "swords"
        elseif t == "gun" or t == "guns" then
            return "guns"
        elseif t == "wear" or t == "accessory" or t == "accessories" then
            return "wear"
        elseif t == "material" or t == "materials" then
            return "materials"
        end
        return "other"
    end

    local function normalizeInventory(raw)
        local inv = emptyInventory()
        local totalEntries = 0
        if type(raw) ~= "table" then
            return inv, 0
        end

        for key, item in pairs(raw) do
            if type(item) == "table" then
                local name = sanitizeScalar(item.Name) or sanitizeScalar(item.name) or (type(key) == "string" and key or nil)
                if type(name) == "string" and name ~= "" then
                    local rawType = sanitizeScalar(item.Type) or sanitizeScalar(item.type) or ""
                    if not isWardrobeOrCosmetic(item, rawType, name) then
                        local bucket = classifyType(rawType)
                        if bucket ~= nil then
                            local count = sanitizeScalar(item.Count) or sanitizeScalar(item.count) or 1
                            local mastery = sanitizeScalar(item.Mastery) or sanitizeScalar(item.mastery)
                            local value = sanitizeScalar(item.Value) or sanitizeScalar(item.value)
                            local rarity = sanitizeScalar(item.Rarity) or sanitizeScalar(item.rarity)
                            local entry = {
                                count = count,
                            }
                            if mastery ~= nil then
                                entry.mastery = mastery
                            end
                            if value ~= nil then
                                entry.value = value
                            end
                            if rarity ~= nil then
                                entry.rarity = rarity
                            end
                            if bucket == "other" and rawType ~= "" then
                                entry.type = rawType
                            end
                            inv[bucket][name] = entry
                            totalEntries = totalEntries + 1
                        end
                    end
                end
            end
        end

        return inv, totalEntries
    end

    local cachedInventory = emptyInventory()
    local cachedInventoryCount = 0
    local cachedInventoryOk = false
    local cachedInventoryTs = 0
    local cachedInventoryErr = nil
    local cachedInventorySource = nil
    local lastInventoryAttempt = 0
    local lastGcScanAttempt = 0
    local inventoryInFlight = false
    local inventoryConsecutiveFailures = 0
    local lastInventoryTeam = ""

    local function scanInventoryFromGc()
        if type(getgc) ~= "function" then
            return nil, 0
        end
        local okGc, objs = pcall(getgc, true)
        if not okGc or type(objs) ~= "table" then
            return nil, 0
        end
        local validTypes = {
            ["blox fruit"] = true,
            ["bloxfruit"] = true,
            ["blox fruits"] = true,
            ["fruit"] = true,
            ["fruits"] = true,
            ["sword"] = true,
            ["gun"] = true,
            ["wear"] = true,
            ["accessory"] = true,
            ["material"] = true,
        }
        local function isFruitDoubleName(nm)
            if type(nm) ~= "string" or #nm < 5 or #nm > 64 then
                return false
            end
            local len = #nm
            if (len % 2) == 1 then
                local mid = math.floor(len / 2) + 1
                if string.sub(nm, mid, mid) == "-" then
                    local left = string.sub(nm, 1, mid - 1)
                    local right = string.sub(nm, mid + 1)
                    if left ~= "" and left == right then
                        return true
                    end
                end
            end
            if string.sub(string.lower(nm), -6) == " fruit" then
                return true
            end
            return false
        end

        local collected = {}
        local seenKeys = {}
        local function addCollected(nm, tp, cnt, rar, mast, val)
            local key = string.lower(tp) .. "::" .. nm
            if not seenKeys[key] then
                seenKeys[key] = true
                table.insert(collected, {
                    Name = nm,
                    Type = tp,
                    Count = cnt,
                    Rarity = rar,
                    Mastery = mast,
                    Value = val,
                })
            end
        end

        local checked = 0
        local MAX_CHECK = 3000000
        for i = 1, #objs do
            checked = checked + 1
            if checked > MAX_CHECK then
                break
            end
            if (checked % 40000) == 0 then
                task.wait()
            end
            local obj = objs[i]
            if type(obj) == "table" then
                local okItem, nm, tp, cnt, rar, mast, val = pcall(function()
                    local n = rawget(obj, "Name") or rawget(obj, "name")
                    if type(n) ~= "string" or #n < 2 or #n > 64 then
                        return nil
                    end
                    local t = rawget(obj, "Type") or rawget(obj, "type")
                    if isWardrobeOrCosmetic(obj, t, n) then
                        return nil
                    end
                    local tl = (type(t) == "string") and string.lower(t) or nil
                    if tl then
                        if not validTypes[tl] then
                            return nil
                        end
                    elseif isFruitDoubleName(n) then
                        t = "Blox Fruit"
                        tl = "blox fruit"
                    else
                        return nil
                    end
                    local c = rawget(obj, "Count") or rawget(obj, "count")
                    local r = rawget(obj, "Rarity") or rawget(obj, "rarity")
                    local m = rawget(obj, "Mastery") or rawget(obj, "mastery")
                    local v = rawget(obj, "Value") or rawget(obj, "value")
                    -- Shop/catalog tables in memory have Value/Rarity without Count; real owned fruits/materials have Count >= 1.
                    if tl == "blox fruit" or tl == "bloxfruit" or tl == "blox fruits" or tl == "fruit" or tl == "fruits" then
                        if type(c) ~= "number" or c < 1 or c > 999 then
                            return nil
                        end
                    elseif tl == "material" then
                        if type(c) ~= "number" or c < 1 then
                            return nil
                        end
                    elseif type(c) ~= "number" and type(r) ~= "number" and type(m) ~= "number" and type(v) ~= "number" then
                        return nil
                    end
                    return n, t, c, r, m, v
                end)
                if okItem and nm then
                    addCollected(nm, tp, cnt, rar, mast, val)
                else
                    -- Also scan dictionary-style fruit tables ONLY when Count >= 1 (excludes static shop/price catalogs)
                    pcall(function()
                        if rawget(obj, "Name") ~= nil or rawget(obj, "Type") ~= nil then
                            return
                        end
                        for k, v in pairs(obj) do
                            if type(k) == "string" and type(v) == "table" then
                                local vt = rawget(v, "Type") or rawget(v, "type")
                                if not isWardrobeOrCosmetic(v, vt, k) then
                                    local vtl = (type(vt) == "string") and string.lower(vt) or nil
                                    local isFruitKey = isFruitDoubleName(k) or (
                                        vtl == "blox fruit" or vtl == "bloxfruit" or vtl == "blox fruits" or vtl == "fruit" or vtl == "fruits"
                                    )
                                    if isFruitKey then
                                        local c = rawget(v, "Count") or rawget(v, "count")
                                        if type(c) == "number" and c >= 1 and c <= 999 then
                                            local r = rawget(v, "Rarity") or rawget(v, "rarity")
                                            local valNum = rawget(v, "Value") or rawget(v, "value")
                                            addCollected(k, "Blox Fruit", c, r, nil, valNum)
                                        end
                                    end
                                end
                            end
                        end
                    end)
                end
            end
        end
        if #collected >= 2 then
            return normalizeInventory(collected)
        end
        return nil, 0
    end

    local function readTeamName()
        local ok, teamName = pcall(function()
            local t = lp.Team
            return (t and t.Name) or ""
        end)
        if ok and type(teamName) == "string" then
            return teamName
        end
        return ""
    end

    local function describeNonTable(label, ok, val)
        if not ok then
            return label .. " error: " .. string.sub(tostring(val), 1, 80)
        end
        return label .. " returned " .. type(val) .. ": " .. string.sub(tostring(val), 1, 80)
    end

    local function triggerInventoryPollIfDue(nowClock, currentTeam)
        if inventoryInFlight then
            return
        end
        if currentTeam ~= "" and currentTeam ~= lastInventoryTeam then
            lastInventoryTeam = currentTeam
            inventoryConsecutiveFailures = 0
            lastInventoryAttempt = 0
        end
        local minInterval = (inventoryConsecutiveFailures >= 3) and INVENTORY_BACKOFF_INTERVAL or INVENTORY_INTERVAL
        if lastInventoryAttempt > 0 and (nowClock - lastInventoryAttempt) < minInterval then
            return
        end
        lastInventoryAttempt = nowClock
        inventoryInFlight = true

        task.spawn(function()
            local okWrap = pcall(function()
                local remotes = ReplicatedStorage:FindFirstChild("Remotes")
                local commf = remotes and remotes:FindFirstChild("CommF_")
                if not commf or not commf:IsA("RemoteFunction") then
                    cachedInventoryErr = "CommF_ not found"
                    inventoryConsecutiveFailures = inventoryConsecutiveFailures + 1
                    return
                end

                local ok, result = pcall(function()
                    return commf:InvokeServer("getInventory")
                end)
                if ok and type(result) == "table" then
                    local inv, count = normalizeInventory(result)
                    cachedInventory = inv
                    cachedInventoryCount = count
                    cachedInventoryOk = true
                    cachedInventoryTs = os.time()
                    cachedInventoryErr = nil
                    cachedInventorySource = "commf_getInventory"
                    inventoryConsecutiveFailures = 0
                    return
                end

                -- Fallback to fruit-only remote if full getInventory failed.
                local okF, fruitsRes = pcall(function()
                    return commf:InvokeServer("getInventoryFruits")
                end)
                if okF and type(fruitsRes) == "table" then
                    local inv = emptyInventory()
                    local count = 0
                    for key, item in pairs(fruitsRes) do
                        if type(item) == "table" then
                            local name = sanitizeScalar(item.Name) or sanitizeScalar(item.name) or (type(key) == "string" and key or nil)
                            local rawType = sanitizeScalar(item.Type) or sanitizeScalar(item.type) or ""
                            if type(name) == "string" and name ~= "" and not isWardrobeOrCosmetic(item, rawType, name) then
                                inv.fruits[name] = {
                                    count = sanitizeScalar(item.Count) or sanitizeScalar(item.count) or 1,
                                    value = sanitizeScalar(item.Value) or sanitizeScalar(item.value),
                                    rarity = sanitizeScalar(item.Rarity) or sanitizeScalar(item.rarity),
                                }
                                count = count + 1
                            end
                        end
                    end
                    cachedInventory = inv
                    cachedInventoryCount = count
                    cachedInventoryOk = true
                    cachedInventoryTs = os.time()
                    cachedInventorySource = "commf_getInventoryFruits"
                    cachedInventoryErr = "fallback:getInventoryFruits (" .. describeNonTable("getInventory", ok, result) .. ")"
                    inventoryConsecutiveFailures = 0
                    return
                end

                -- Fallback 2: read client-side cached inventory tables via getgc(true) (no network call, max 1x/60s)
                if (nowClock - lastGcScanAttempt) >= 60 or lastGcScanAttempt == 0 then
                    lastGcScanAttempt = nowClock
                    local gcInv, gcCount = scanInventoryFromGc()
                    if gcInv and gcCount > 0 then
                        cachedInventory = gcInv
                        cachedInventoryCount = gcCount
                        cachedInventoryOk = true
                        cachedInventoryTs = os.time()
                        cachedInventorySource = "gc_cache"
                        cachedInventoryErr = "gc_cache_fallback: " .. describeNonTable("getInventory", ok, result) .. "; " .. describeNonTable("getInventoryFruits", okF, fruitsRes)
                        inventoryConsecutiveFailures = 0
                        return
                    end
                end

                inventoryConsecutiveFailures = inventoryConsecutiveFailures + 1
                cachedInventoryErr = describeNonTable("getInventory", ok, result) .. "; " .. describeNonTable("getInventoryFruits", okF, fruitsRes)
            end)
            if not okWrap then
                inventoryConsecutiveFailures = inventoryConsecutiveFailures + 1
                cachedInventoryErr = "inventory poll error"
            end
            inventoryInFlight = false
        end)
    end

    local function readMemoryTags()
        local mem = {}
        local total = nil
        pcall(function()
            local t = Stats:GetTotalMemoryUsageMb()
            if type(t) == "number" and t == t and t < math.huge then
                total = math.floor(t * 10 + 0.5) / 10
            end
        end)
        pcall(function()
            for _, tag in ipairs(Enum.DeveloperMemoryTag:GetEnumItems()) do
                local ok, mb = pcall(function()
                    return Stats:GetMemoryUsageMbForTag(tag)
                end)
                if ok and type(mb) == "number" and mb == mb and mb >= 1.0 then
                    mem[tag.Name] = math.floor(mb * 10 + 0.5) / 10
                end
            end
        end)
        return total, mem
    end

    local cachedMissionLabel = nil
    local cachedEngineLabel = nil
    local lastKaitunScanClock = -100

    local function trimStr(s)
        if type(s) ~= "string" then
            return ""
        end
        return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
    end

    local function cleanHudText(s)
        if type(s) ~= "string" then
            return ""
        end
        local firstLine = string.match(s, "^[^\r\n]+") or s
        local noTags = string.gsub(firstLine, "<[^>]+>", "")
        return trimStr(noTags)
    end

    local function normalizeHeaderKey(s)
        local low = string.lower(trimStr(s))
        low = string.gsub(low, "[%.:%-%|•·]+%s*$", "")
        return trimStr(low)
    end

    local function isHudHeaderOrEmpty(low)
        local norm = normalizeHeaderKey(low)
        if norm == "" or norm == "n/a" or norm == "none" or norm == "null" or norm == "-" then
            return true
        end
        if string.find(norm, "active mission", 1, true) or string.find(norm, "auxiliary", 1, true) then
            return true
        end
        if norm == "main task" or norm == "sub task" then
            return true
        end
        if norm == "engine" or (string.sub(norm, -6) == "engine" and #norm <= 12) then
            return true
        end
        return false
    end

    local function findSiblingValueText(headerLabel, headerLower)
        local parent = headerLabel and headerLabel.Parent
        if not parent then
            return nil
        end
        local okPos, hPos = pcall(function()
            return headerLabel.AbsolutePosition
        end)
        local okSz, hSz = pcall(function()
            return headerLabel.AbsoluteSize
        end)
        local hRight = (okPos and hPos and okSz and hSz) and (hPos.X + hSz.X) or nil

        local function pickBestFrom(list, requireSameRow)
            local best = nil
            local bestScore = 1e9
            for _, sib in ipairs(list) do
                if sib ~= headerLabel and sib:IsA("TextLabel") then
                    local okT, txt = pcall(function()
                        return sib.Text
                    end)
                    if okT and type(txt) == "string" then
                        local clean = cleanHudText(txt)
                        local low = normalizeHeaderKey(clean)
                        if #clean >= 2 and #clean <= 140 and low ~= headerLower and not isHudHeaderOrEmpty(low) then
                            local score = nil
                            if okPos and hPos then
                                local okSp, sPos = pcall(function()
                                    return sib.AbsolutePosition
                                end)
                                if okSp and sPos then
                                    local dx = math.abs(sPos.X - hPos.X)
                                    local dy = sPos.Y - hPos.Y
                                    local sameRowRight = (math.abs(dy) <= 22) and (sPos.X > hPos.X + 8)
                                    if sameRowRight then
                                        local gapX = hRight and math.max(0, sPos.X - hRight) or dx
                                        if gapX <= 360 then
                                            score = math.abs(dy) * 4 + gapX
                                        end
                                    elseif not requireSameRow then
                                        if dy >= -4 and dx <= 80 then
                                            score = 100 + dx + math.abs(dy)
                                        else
                                            score = 5000 + dx + math.abs(dy)
                                        end
                                    end
                                end
                            elseif not requireSameRow then
                                score = 1000
                            end
                            if score ~= nil and score < bestScore then
                                bestScore = score
                                best = sib
                            end
                        end
                    end
                end
            end
            return best
        end

        local ok, siblings = pcall(function()
            return parent:GetChildren()
        end)
        if ok and type(siblings) == "table" then
            local found = pickBestFrom(siblings, false)
            if found then
                return found
            end
        end

        local grand = parent.Parent
        if grand and okPos and hPos then
            local okG, descs = pcall(function()
                return grand:GetDescendants()
            end)
            if okG and type(descs) == "table" then
                return pickBestFrom(descs, true)
            end
        end
        return nil
    end

    local function readKaitunStatus(nowClock)
        local function readLabelText(lbl)
            if not lbl then
                return nil
            end
            local okP, parent = pcall(function()
                return lbl.Parent
            end)
            if not okP or not parent then
                return nil
            end
            local okT, txt = pcall(function()
                return lbl.Text
            end)
            if not okT or type(txt) ~= "string" then
                return nil
            end
            local clean = cleanHudText(txt)
            local low = normalizeHeaderKey(clean)
            if isHudHeaderOrEmpty(low) then
                return nil
            end
            return string.sub(clean, 1, 140)
        end

        local missionTxt = readLabelText(cachedMissionLabel)
        local engineTxt = readLabelText(cachedEngineLabel)
        if not missionTxt then
            cachedMissionLabel = nil
        end
        if not engineTxt then
            cachedEngineLabel = nil
        end

        if (not cachedMissionLabel or not cachedEngineLabel) and (nowClock - lastKaitunScanClock) >= 30 then
            lastKaitunScanClock = nowClock
            local roots = {}
            if type(gethui) == "function" then
                local okH, hui = pcall(gethui)
                if okH and hui then
                    table.insert(roots, hui)
                end
            end
            table.insert(roots, CoreGui)
            local pgui = lp:FindFirstChild("PlayerGui")
            if pgui then
                table.insert(roots, pgui)
            end

            for _, rootGui in ipairs(roots) do
                if cachedMissionLabel and cachedEngineLabel then
                    break
                end
                local okD, descs = pcall(function()
                    return rootGui:GetDescendants()
                end)
                if okD and type(descs) == "table" then
                    for _, inst in ipairs(descs) do
                        if inst:IsA("TextLabel") then
                            local okT, rawT = pcall(function()
                                return inst.Text
                            end)
                            if okT and type(rawT) == "string" then
                                local clean = cleanHudText(rawT)
                                local low = normalizeHeaderKey(clean)
                                if not cachedMissionLabel and (low == "active mission" or low == "main task") then
                                    cachedMissionLabel = findSiblingValueText(inst, low)
                                elseif not cachedEngineLabel and (
                                    low == "engine"
                                    or low == "sub task"
                                    or (string.sub(low, -6) == "engine" and #low <= 12)
                                ) then
                                    cachedEngineLabel = findSiblingValueText(inst, low)
                                end
                            end
                        end
                        if cachedMissionLabel and cachedEngineLabel then
                            break
                        end
                    end
                end
            end
            missionTxt = readLabelText(cachedMissionLabel)
            engineTxt = readLabelText(cachedEngineLabel)
        end

        return missionTxt or "", engineTxt or ""
    end

    local V3_SKILL_NAMES = {
        ["last resort"] = true,        -- Human V3
        ["agility"] = true,            -- Mink / Rabbit V3
        ["water body"] = true,         -- Fishman / Shark V3
        ["heavenly blood"] = true,     -- Skypiea / Angel V3
        ["energy core"] = true,        -- Cyborg V3
        ["heightened senses"] = true,  -- Ghoul V3
        ["primordial reign"] = true,   -- Draco V3
    }

    local RACE_STAGE_RANK = { V1 = 1, V2 = 2, V3 = 3, V4 = 4 }
    local RACE_POLL_INTERVAL = 60

    local cachedRaceName = ""
    local cachedRaceStage = ""
    local cachedRaceStageSource = ""
    local cachedAlchemistStatus = nil
    local cachedWenlockStatus = nil
    local lastRacePollClock = 0
    local racePollInFlight = false

    local function normalizeStageTag(v)
        if type(v) == "number" then
            local n = math.floor(v + 0.5)
            if n >= 1 and n <= 4 then
                return "V" .. tostring(n)
            end
        elseif type(v) == "string" then
            local s = string.upper((string.gsub(v, "^%s*(.-)%s*$", "%1")))
            if s == "V1" or s == "V2" or s == "V3" or s == "V4" then
                return s
            end
            local d = string.match(s, "V([1-4])")
            if d then
                return "V" .. d
            end
        end
        return ""
    end

    local function readRaceLocalSignals(dataFolder, toolsMap)
        local localStage = ""
        local localSource = ""
        local hasEvolved = false

        local raceObj = dataFolder and dataFolder:FindFirstChild("Race")
        if raceObj then
            if raceObj:FindFirstChild("Evolved") ~= nil then
                hasEvolved = true
            end
            for _, childName in ipairs({ "Stage", "Version", "Tier", "Awakening" }) do
                local sub = raceObj:FindFirstChild(childName)
                if sub and sub:IsA("ValueBase") then
                    local tag = normalizeStageTag(sanitizeScalar(sub.Value))
                    if tag ~= "" and (RACE_STAGE_RANK[tag] or 0) > (RACE_STAGE_RANK[localStage] or 0) then
                        localStage = tag
                        localSource = "data_race_" .. string.lower(childName)
                    end
                end
            end
        end

        if dataFolder then
            for _, childName in ipairs({ "RaceStage", "RaceVersion" }) do
                local sub = dataFolder:FindFirstChild(childName)
                if sub and sub:IsA("ValueBase") then
                    local tag = normalizeStageTag(sanitizeScalar(sub.Value))
                    if tag ~= "" and (RACE_STAGE_RANK[tag] or 0) > (RACE_STAGE_RANK[localStage] or 0) then
                        localStage = tag
                        localSource = "data_" .. string.lower(childName)
                    end
                end
            end
        end

        for tname, _ in pairs(toolsMap or {}) do
            local low = string.lower((string.gsub(tostring(tname), "^%s*(.-)%s*$", "%1")))
            if low == "awakening" then
                localStage = "V4"
                localSource = "tool_awakening"
                break
            elseif V3_SKILL_NAMES[low] and (RACE_STAGE_RANK["V3"] > (RACE_STAGE_RANK[localStage] or 0)) then
                localStage = "V3"
                localSource = "v3_skill"
            end
        end

        local char = lp.Character
        if char and (RACE_STAGE_RANK[localStage] or 0) < 4 then
            if char:FindFirstChild("Awakening") ~= nil or char:FindFirstChild("RaceTransformed") ~= nil then
                localStage = "V4"
                localSource = char:FindFirstChild("Awakening") ~= nil and "tool_awakening" or "char_race_transformed"
            end
        end

        if hasEvolved and (RACE_STAGE_RANK[localStage] or 0) < 2 then
            localStage = "V2"
            localSource = "data_race_evolved"
        end

        return localStage, localSource, hasEvolved
    end

    local function triggerRacePollIfDue(nowClock, currentRace)
        if currentRace == "" then
            return
        end
        if currentRace ~= cachedRaceName then
            cachedRaceName = currentRace
            cachedRaceStage = ""
            cachedRaceStageSource = ""
            cachedAlchemistStatus = nil
            cachedWenlockStatus = nil
            lastRacePollClock = 0
        end
        if cachedRaceStage == "V4" then
            return
        end
        if racePollInFlight then
            return
        end
        if lastRacePollClock > 0 and (nowClock - lastRacePollClock) < RACE_POLL_INTERVAL then
            return
        end
        lastRacePollClock = nowClock
        racePollInFlight = true

        task.spawn(function()
            pcall(function()
                local remotes = ReplicatedStorage:FindFirstChild("Remotes")
                local commf = remotes and remotes:FindFirstChild("CommF_")
                if not commf or not commf:IsA("RemoteFunction") then
                    return
                end
                local okA, resA = pcall(function()
                    return commf:InvokeServer("Alchemist", "1")
                end)
                if okA and resA ~= nil then
                    cachedAlchemistStatus = sanitizeScalar(resA)
                end
                local okW, resW = pcall(function()
                    return commf:InvokeServer("Wenlocktoad", "1")
                end)
                if okW and resW ~= nil then
                    cachedWenlockStatus = sanitizeScalar(resW)
                end
            end)
            racePollInFlight = false
        end)
    end

    local function resolveRaceStage(currentRace, dataFolder, toolsMap)
        if currentRace == "" then
            return "", "", false
        end
        if currentRace ~= cachedRaceName then
            cachedRaceName = currentRace
            cachedRaceStage = ""
            cachedRaceStageSource = ""
            cachedAlchemistStatus = nil
            cachedWenlockStatus = nil
            lastRacePollClock = 0
        end

        local stage, src, hasEvolved = readRaceLocalSignals(dataFolder, toolsMap)

        if cachedWenlockStatus == -2 and (RACE_STAGE_RANK["V3"] > (RACE_STAGE_RANK[stage] or 0)) then
            stage = "V3"
            src = "commf_wenlocktoad"
        elseif cachedAlchemistStatus == -2 and (RACE_STAGE_RANK["V2"] > (RACE_STAGE_RANK[stage] or 0)) then
            stage = "V2"
            src = "commf_alchemist"
        end

        if stage == "" and (RACE_STAGE_RANK[cachedRaceStage] or 0) == 0 then
            if cachedAlchemistStatus ~= nil and cachedAlchemistStatus ~= -2 then
                stage = "V1"
                src = "commf_alchemist"
            elseif dataFolder and dataFolder:FindFirstChild("Race") ~= nil and not hasEvolved then
                stage = "V1"
                src = "default_v1"
            end
        end

        if (RACE_STAGE_RANK[stage] or 0) >= (RACE_STAGE_RANK[cachedRaceStage] or 0) and stage ~= "" then
            cachedRaceStage = stage
            cachedRaceStageSource = src
        end

        return cachedRaceStage, cachedRaceStageSource, hasEvolved
    end

    local function emitSnapshot(includeInventory)
        local nowClock = os.clock()
        local currentTeam = readTeamName()
        if includeInventory then
            triggerInventoryPollIfDue(nowClock, currentTeam)
        end

        local dataFolder = lp:FindFirstChild("Data")
        local leaderstatsFolder = lp:FindFirstChild("leaderstats")
        local memTotalMb, memTags = readMemoryTags()
        local kaitunMission, kaitunEngine = readKaitunStatus(nowClock)
        local dataVals = readValueChildren(dataFolder)
        local toolsVals = readTools()
        local currentRace = type(dataVals.Race) == "string" and dataVals.Race or ""
        if includeInventory and currentRace ~= "" then
            triggerRacePollIfDue(nowClock, currentRace)
        end
        local raceStage, raceStageSource, raceEvolved = resolveRaceStage(currentRace, dataFolder, toolsVals)

        local payload = {
            schema_version = SCHEMA_VERSION,
            ts = os.time(),
            uptime = math.floor(nowClock),
            username = lp.Name,
            user_id = lp.UserId,
            hwid = runtimeHwid,
            has_setfflag = (type(setfflag) == "function"),
            mem_total_mb = memTotalMb,
            mem_tags_mb = memTags,
            team = currentTeam,
            place_id = tostring(game.PlaceId),
            job_id = tostring(game.JobId or ""),
            kaitun_mission = kaitunMission,
            kaitun_engine = kaitunEngine,
            race_stage = raceStage,
            race_stage_source = raceStageSource,
            race_evolved = raceEvolved,
            data = dataVals,
            stats = readNestedStats(dataFolder),
            leaderstats = readValueChildren(leaderstatsFolder),
            tools = toolsVals,
            inventory = cachedInventory,
            inventory_count = cachedInventoryCount,
            inventory_ok = cachedInventoryOk,
            inventory_ts = cachedInventoryTs,
            inventory_source = cachedInventorySource,
            inventory_error = cachedInventoryErr,
            recent_notifications = recentNotifications,
            character_pos = readCharacterPos(),
            error_message = lastErrorMsg,
            error_at = lastErrorAt,
        }

        local okJson, encoded = pcall(function()
            return HttpService:JSONEncode(payload)
        end)
        if okJson and type(encoded) == "string" and #encoded > 2 then
            pcall(writefile, USER_OUTPUT_FILE, encoded)
            pcall(writefile, OUTPUT_FILE, encoded)
        end
    end

    -- Emit an immediate lightweight heartbeat first, then start full polling (including inventory after 5s).
    pcall(emitSnapshot, false)
    task.wait(5)

    while true do
        pcall(emitSnapshot, true)
        task.wait(FAST_INTERVAL)
    end
end)
