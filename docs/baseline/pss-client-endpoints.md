# Pixel Starships client endpoint inventory (macOS 1.04)

Evidence source for the [compatibility ledger](compatibility-ledger.md). It records the
endpoints the shipping macOS client carries, read out of its own Unity IL2CPP metadata.
Nothing here was observed at runtime: the evidence class is `static-analysis`.

## Provenance

| Field | Value |
| --- | --- |
| App | `com.savysoda.pixelStarships` 1.04 (build 19729) |
| Engine | Unity 6000.0.85f2 (b028303d8e7d), IL2CPP, metadata version 31 |
| Artifact | `Contents/Resources/Data/il2cpp_data/Metadata/global-metadata.dat` |
| Artifact SHA-256 | `61ae66fe22e29b6d8fabcf4d744ad84ad8979e2ab3cf882cbda8a1a66cf945cc` |
| Distribution channel | InJoy (ChannelID 27); Unity services environment `production` |
| Observed | 2026-12-15 |
| Method | REA `inspect-il2cpp-metadata` (`rea-agents@latest`), string literal table |
| Decoded | 28928 string literals, 23923 types, 170867 methods, 149 assembly images |

The same inventory is machine-readable in [pss-client-endpoints.json](pss-client-endpoints.json).

## What this shows

The client carries **310 service/method endpoints across 33 services** as request templates in its literal table, for example
`/RoomService/RebuildAmmo3?ammoCategory={0}&clientDateTime={1}&checksum={2}&accessToken={3}`.

A literal is the client's own request template. It shows the client still carries the call
and names its parameters. It does not show the server accepts the call, what it replies, or
that a checksum still validates. Entries backed only by this document stay weak in the ledger.

## Game API services

### AchievementService (4)

- `AchievementService/CheckAchievement` - -
- `AchievementService/CollectAchievement` - -
- `AchievementService/ListAchievementDesigns2` - -
- `AchievementService/ListAchievementsOfAUser` - -

### AllianceService (24)

- `AllianceService/ApproveApplicant` - -
- `AllianceService/BorrowCharacter` - -
- `AllianceService/CollectInfrastructureRewards` - accessToken, checksum, clientDateTime
- `AllianceService/CreateAlliance2` - accessToken, allianceSpriteId, minTrophyRequired, requiresApproval
- `AllianceService/CreateStarbase` - -
- `AllianceService/DonateItems` - -
- `AllianceService/DonateStarbux` - -
- `AllianceService/ExtendDonatedCharacterDuration` - -
- `AllianceService/GetAlliance` - -
- `AllianceService/GetControllingStarbaseUser` - -
- `AllianceService/GetUser` - -
- `AllianceService/GiveCharacter` - -
- `AllianceService/InteractWithStarbaseRoom` - -
- `AllianceService/JoinAlliance` - -
- `AllianceService/LeaveAlliance` - -
- `AllianceService/ListAlliancesByChampionshipScoreRanking` - accessToken, to
- `AllianceService/ListAlliancesByRanking` - -
- `AllianceService/ListAlliancesWithDivision` - -
- `AllianceService/ListCharactersGivenInAlliance` - -
- `AllianceService/ListUserInfrastructureCollection` - -
- `AllianceService/ListUsers2` - -
- `AllianceService/SearchAlliances` - -
- `AllianceService/SetMembership` - -
- `AllianceService/UpdateAlliance2` - -

### AnimationService (1)

- `AnimationService/ListAnimations` - -

### BackgroundService (1)

- `BackgroundService/ListBackgrounds` - -

### BattleService (14)

- `BattleService/CreateEngagementBattle` - accessToken, attackingGroupUserId, checksum, clientDateTime, defendingGroupUserId
- `BattleService/CreateStarBattle5` - accessToken, checksum, clientDateTime, searchNumber, value
- `BattleService/CreateTestBattle` - -
- `BattleService/FinaliseBattle999` - accessToken, attackingShipHp, checksum, clientEndFrame, clientOutcomeType, clientResultString, clientVersion
- `BattleService/GetEngagement` - accessToken, checksum, clientDateTime
- `BattleService/JoinEngagement` - accessToken, checksum, clientDateTime, engagementSide
- `BattleService/ListEngagementBattles` - accessToken, clientDateTime, skip
- `BattleService/ListEngagementBattlesForEngagement` - accessToken, clientDateTime, skip, take
- `BattleService/RejectBattle2` - -
- `BattleService/RunFrame` - -
- `BattleService/ScanBattle` - -
- `BattleService/UpdateManualCommands` - -
- `BattleService/VerifyBattle2` - accessToken, attackingShipHp, battleSyncEntity, checksum, clientEndFrame, clientOutcomeType, clientResultString, description, score, syncErrorType, syncStatus
- `BattleService/VerifyReplayBattle` - accessToken, checksum, clientDateTime, defendingClientEndFrame, defendingClientOutcomeType

### ChallengeService (6)

- `ChallengeService/CancelChallengeBattle` - -
- `ChallengeService/CollectReward` - -
- `ChallengeService/JoinChallenge2` - -
- `ChallengeService/ListAllChallengeDesigns2` - -
- `ChallengeService/ListChallengeLadder` - accessToken
- `ChallengeService/UpdateLoadingPercentage` - -

### CharacterService (28)

- `CharacterService/BlendCharacter` - -
- `CharacterService/ConsumeCharacter` - -
- `CharacterService/CopyCharacterActions` - -
- `CharacterService/CreateCharacterAction` - -
- `CharacterService/CreateMissionCharacter` - -
- `CharacterService/DeleteCharacter` - -
- `CharacterService/DeleteCharacterAction` - -
- `CharacterService/DeleteCharacterActions` - -
- `CharacterService/Draw` - -
- `CharacterService/EditCharacterAction` - -
- `CharacterService/FixInvalidEquipment` - -
- `CharacterService/ListAllCharacterDesignActions` - -
- `CharacterService/ListAllCharacterDesigns2` - -
- `CharacterService/ListAllCharactersOfUser` - -
- `CharacterService/ListAllDrawDesigns` - -
- `CharacterService/ListCharacterActionsByShipId` - -
- `CharacterService/MarkCharactersNotNew` - -
- `CharacterService/MoveCharacterAction` - -
- `CharacterService/MoveCharacterToRoom` - -
- `CharacterService/PrestigeCharacters` - -
- `CharacterService/PrestigeResult` - characterDesignId2
- `CharacterService/RedeemItem2` - -
- `CharacterService/RemoveItem` - -
- `CharacterService/SetFlags` - -
- `CharacterService/SpeedUpEgg` - -
- `CharacterService/UnequipItems` - accessToken
- `CharacterService/UpgradeCharacter` - -
- `CharacterService/WearItem` - -

### CollectionService (1)

- `CollectionService/ListAllCollectionDesigns` - -

### DesignService (3)

- `DesignService/ListAllDesigns7` - -
- `DesignService/ListAllDynamicDesigns` - -
- `DesignService/ListAllStaticDesigns2` - -

### DivisionService (1)

- `DivisionService/ListAllDivisionDesigns2` - -

### FileService (2)

- `FileService/ListFiles4` - -
- `FileService/ListSprites2` - -

### GalaxyService (26)

- `GalaxyService/CheckMarker` - accessToken, checksum, clientDateTime
- `GalaxyService/CollectMarker2` - accessToken, checksum, clientDateTime
- `GalaxyService/CollectMiningDrone` - accessToken, checksum, clientDateTime
- `GalaxyService/CreateEngagementMarker` - accessToken, checksum, clientDateTime, cost, engagementType
- `GalaxyService/DeployMiningDrone` - accessToken, checksum, clientDateTime
- `GalaxyService/GetStarSystemDetails` - accessToken
- `GalaxyService/GoTo` - accessToken, checksum, clientDateTime
- `GalaxyService/ListDeployedMiningDrones` - -
- `GalaxyService/ListInfrastructureDesigns` - designVersion
- `GalaxyService/ListMarkerGeneratorDesigns` - clientDateTime, designVersion
- `GalaxyService/ListPlanets` - designVersion
- `GalaxyService/ListStarSystemDetails` - -
- `GalaxyService/ListStarSystemInfrastructureDesigns` - designVersion
- `GalaxyService/ListStarSystemLinks` - -
- `GalaxyService/ListStarSystemMarkers` - -
- `GalaxyService/ListStarSystemMarkersAndUserMarkers` - -
- `GalaxyService/ListStarSystems` - designVersion
- `GalaxyService/ListUserMarkers2` - -
- `GalaxyService/ListUserStarSystems` - -
- `GalaxyService/PurchaseFromMarker3` - accessToken, argument, purchaseItemString, starbuxConversion
- `GalaxyService/SpeedUpExploring` - accessToken, checksum, clientDateTime
- `GalaxyService/SpeedUpMining` - accessToken, checksum, clientDateTime
- `GalaxyService/SpeedUpTravelling` - -
- `GalaxyService/SpeedUpUserMining` - accessToken, checksum, clientDateTime
- `GalaxyService/UpdateMarkerMovement` - accessToken, checksum, clientDateTime
- `GalaxyService/UpgradeInfrastructure` - accessToken, checksum, clientDateTime, starSystemInfrastructureId

### HistoryService (1)

- `HistoryService/PriceHistory` - -

### ItemService (15)

- `ItemService/ActivateItem5` - accessToken, argument, checksum, clientDateTime, quantity, targetId
- `ItemService/ActivateRenameItem` - -
- `ItemService/CombineItem4` - accessToken, checksum, clientDateTime, itemDesignId, quantity
- `ItemService/ConsumeItem2` - -
- `ItemService/DeleteAmmo` - accessToken, remainingQuantity, roomId, targetItemDesignString
- `ItemService/DeleteItem3` - accessToken, remainingQuantity
- `ItemService/FixUnsynchronizedItems` - -
- `ItemService/GiftItem` - -
- `ItemService/ListItemDesignActions` - -
- `ItemService/ListItemDesigns2` - -
- `ItemService/ListItemsOfAShip` - -
- `ItemService/MarkItemsNotNew` - -
- `ItemService/RepairBrokenModules` - accessToken, checksum, clientDateTime, itemid, quantity
- `ItemService/SetFlags` - accessToken, flags
- `ItemService/UpdateLegendaryItems` - -

### LadderService (3)

- `LadderService/FindUserRanking` - -
- `LadderService/ListUsersByChampionshipScoreRanking` - accessToken, to
- `LadderService/ListUsersByRanking` - -

### LeagueService (1)

- `LeagueService/ListLeagues2` - -

### LiveOpsService (4)

- `LiveOpsService/BuyExpiredSale` - accessToken, checksum, clientDateTime
- `LiveOpsService/GetCatalogQuantity` - -
- `LiveOpsService/GetTodayLiveOps2` - deviceType
- `LiveOpsService/ListExpiredSales` - -

### MarketService (3)

- `MarketService/ListSalesByItemDesignId` - from, saleStatus, to
- `MarketService/Purchase4` - accessToken, allowConversion, checksum, clientDateTime
- `MarketService/SellItem3` - -

### MessageService (18)

- `MessageService/ActionMessage` - -
- `MessageService/CollectGiftReward` - -
- `MessageService/CollectReward2` - -
- `MessageService/DeleteAllianceMessage` - accessToken, checksum, clientDateTime
- `MessageService/ListActiveMarketplaceMessages5` - accessToken, currencyType, itemDesignId, rarity, userId
- `MessageService/ListActiveMarketplaceMessages6` - accessToken, currencyType, itemDesignId, rarity, userId
- `MessageService/ListImportantMessagesForUser` - -
- `MessageService/ListMessagesForChannelKey` - -
- `MessageService/ListMessagesForChannelKeyAndActivityType` - accessToken, activityType
- `MessageService/ListPrivateMessages` - -
- `MessageService/ListSystemMessagesForUser3` - -
- `MessageService/SendAllianceAnnouncementMessage` - -
- `MessageService/SendAllianceMessage2` - -
- `MessageService/SendAllianceReplay` - -
- `MessageService/SendMessage3` - -
- `MessageService/SendPrivateMessage3` - -
- `MessageService/ShareReplayFriend` - -
- `MessageService/UpdateUnreadMessages` - accessToken

### MissionService (4)

- `MissionService/CollectExplorationReward` - accessToken, checksum, clientDateTime
- `MissionService/ListAllMissionDesigns4` - -
- `MissionService/ListCompletedMissionEvents` - -
- `MissionService/TestMission` - -

### PromotionService (2)

- `PromotionService/FixUserPromotions` - -
- `PromotionService/ListAllPromotionDesigns2` - -

### ResearchService (6)

- `ResearchService/AddResearch` - -
- `ResearchService/CancelResearch` - -
- `ResearchService/ListAllResearchDesigns2` - -
- `ResearchService/ListAllResearches` - -
- `ResearchService/SpeedUpResearchUsingBoostGauge` - -
- `ResearchService/SpeedUpResearchUsingCredits` - -

### RewardService (2)

- `RewardService/BuyReward2` - -
- `RewardService/ListAllRewardDesigns2` - -

### RoomDesignSpriteService (1)

- `RoomDesignSpriteService/ListRoomDesignSprites2` - -

### RoomService (35)

- `RoomService/AddItemIdToRoom` - accessToken, checksum, clientDateTime, itemId
- `RoomService/BuyMissile4` - accessToken, itemDesignString, manufactureStartDate, targetItemDesignString
- `RoomService/BuyRoom2` - -
- `RoomService/CancelRoomUpgrade` - -
- `RoomService/CollectAllResources` - -
- `RoomService/CollectResources3` - accessToken, amount, checksum, collectDate
- `RoomService/CollectSalvageItems` - -
- `RoomService/CopyRoomActions` - -
- `RoomService/CreateRoomAction` - -
- `RoomService/DeleteRoomAction` - -
- `RoomService/DeleteRoomActions` - -
- `RoomService/EditRoomAction` - -
- `RoomService/ListActionTypes2` - designVersion
- `RoomService/ListAllRoomActionsOfShip` - -
- `RoomService/ListConditionTypes2` - designVersion
- `RoomService/ListCraftDesigns` - -
- `RoomService/ListMissileDesigns` - -
- `RoomService/ListRoomDesignPurchase` - -
- `RoomService/ListRoomDesigns2` - -
- `RoomService/ListRoomsViaAccessToken` - -
- `RoomService/MoveItemIdToRoom3` - accessToken, checksum, clientDateTime, itemId, toRoomId
- `RoomService/MoveRoom` - -
- `RoomService/MoveRoomAction` - -
- `RoomService/RebuildAmmo3` - accessToken, checksum, clientDateTime
- `RoomService/Refill2` - accessToken, checksum, clientDateTime
- `RoomService/RemoveItemIdFromRoom` - accessToken, checksum, clientDateTime, itemId
- `RoomService/RemoveRoom` - -
- `RoomService/SetRoomPriority` - accessToken, priority
- `RoomService/SetTargetManufactureString` - accessToken, targetItemDesignString
- `RoomService/SpeedUpBuildingMissilesUsingCredits` - -
- `RoomService/SpeedUpRoomConstructionUsingBoostGauge` - -
- `RoomService/SpeedUpRoomConstructionUsingCredits` - -
- `RoomService/SwapRoom` - accessToken, newRoomId
- `RoomService/UpdateItemIdsForRoom2` - accessToken, checksum, clientDateTime, itemIds
- `RoomService/UpgradeRoom2` - -

### SeasonService (2)

- `SeasonService/ListAllSeasonDesigns` - clientDateTime, designVersion, languageKey
- `SeasonService/RushToNextTier` - -

### SettingService (2)

- `SettingService/GetLatestVersion4` - deviceType
- `SettingService/ListAllNewsDesigns` - designVersion

### ShipService (19)

- `ShipService/ChooseShip2` - accessToken, raceType, shipDesignId
- `ShipService/CustomiseShip3` - -
- `ShipService/GetCurrentResources` - -
- `ShipService/GetShipByUserId` - accessToken, clientDateTime
- `ShipService/GetShipLayout2` - accessToken
- `ShipService/InspectShip2` - accessToken
- `ShipService/InspectShipViaShipId` - accessToken
- `ShipService/InspectStarbase` - accessToken
- `ShipService/InspectStarbaseViaShipId` - accessToken
- `ShipService/ListAllShipDesigns2` - -
- `ShipService/ListShipLayouts` - accessToken
- `ShipService/SaveShipLayout` - accessToken, shipId, shipLayoutName
- `ShipService/ScanShip4` - accessToken, battleId, isTournament
- `ShipService/SpeedUpShipConstructionUsingBoostGauge` - -
- `ShipService/SpeedUpShipUpgradeUsingCredits2` - -
- `ShipService/TransformShip` - -
- `ShipService/UpdateShipSkin` - -
- `ShipService/UpdateShipStickers` - -
- `ShipService/UpgradeShip` - -

### SituationService (2)

- `SituationService/ListSituationDesigns` - -
- `SituationService/ListSituations` - -

### StatsService (2)

- `StatsService/CrashTest` - -
- `StatsService/MalformedAchievementDesignTest` - -

### TaskService (5)

- `TaskService/CollectTaskCompletion` - accessToken
- `TaskService/ListAllTaskDesigns2` - -
- `TaskService/ListTasksOfAUser` - -
- `TaskService/RerollDailyTask` - accessToken
- `TaskService/RerollDailyTasks` - -

### TrainingService (7)

- `TrainingService/AddTraining` - -
- `TrainingService/CancelTraining` - -
- `TrainingService/FinishTraining` - -
- `TrainingService/GetTrainingUpdate` - accessToken
- `TrainingService/ListAllTrainingDesigns2` - -
- `TrainingService/SpeedUpTrainingUsingBoostGauge` - -
- `TrainingService/SpeedUpTrainingUsingCredits` - -

### UserService (65)

- `UserService/AcceptFriendRequest` - -
- `UserService/AddFriend2` - -
- `UserService/AddGamecenterFriends` - -
- `UserService/AddStarbux2` - accessToken, checksum, clientDateTime
- `UserService/AddStatus` - -
- `UserService/AddVIPAdRewards` - accessToken, checksum
- `UserService/AuthorizeFirebaseToken` - -
- `UserService/CancelFriendRequest` - -
- `UserService/ClaimPleyPurchase` - -
- `UserService/CollectDailyLegendaryRewards` - -
- `UserService/CollectDailyReward2` - -
- `UserService/ConfirmAccountDeletionCode` - -
- `UserService/ConvertStarbuxToItem` - -
- `UserService/ConvertStarbuxToItems` - -
- `UserService/ConvertStarbuxToSupply` - -
- `UserService/DeclineFriendRequest` - -
- `UserService/DeleteAccount` - accessToken, checksum
- `UserService/GenerateKey` - -
- `UserService/GetCurrentUser` - -
- `UserService/GetPleyPurchaseItemInfo` - -
- `UserService/HeartBeat4` - -
- `UserService/ListFriends` - -
- `UserService/ListSkinSets2` - clientDateTime, designVersion
- `UserService/ListSkins2` - clientDateTime, designVersion
- `UserService/ListUserSkins` - -
- `UserService/NewAccount` - -
- `UserService/OptOutLegendaryLeague` - -
- `UserService/PurchaseCatalog2` - -
- `UserService/PurchasePromotion` - accessToken, checksum, clientDateTime
- `UserService/PurchaseSkin` - accessToken, checksum, clientDateTime
- `UserService/PurchaseStarbux4` - accessToken, deviceType, isProduction, promotionDesignId, starbux, transactionKey
- `UserService/PusherAuth` - -
- `UserService/RedeemCode` - -
- `UserService/RegisterUser4` - -
- `UserService/RemoveFriend` - -
- `UserService/RemoveStatus` - -
- `UserService/ReportUser` - -
- `UserService/ReportUser2` - -
- `UserService/RushBoostGauge` - -
- `UserService/SearchUser` - -
- `UserService/SearchUsers` - -
- `UserService/SetAdvertisementIntent` - accessToken, argument
- `UserService/SetAmmoSkins` - accessToken, skinSetId
- `UserService/SetAuthenticationType` - -
- `UserService/SetCreatorCode` - -
- `UserService/SetGenderType` - -
- `UserService/SetRaceType` - -
- `UserService/SetSkin4` - accessToken, applyAll, id, skinId, skinSetId
- `UserService/SetStarshipName2` - -
- `UserService/SetTipStatus` - accessToken
- `UserService/SetTutorialStatus` - -
- `UserService/SetWishlist` - accessToken, checksum, clientDateTime, itemId, wishlistString
- `UserService/SubmitQuiz` - -
- `UserService/UnignoreUser` - -
- `UserService/UpdateUserLanguageKey` - -
- `UserService/UseIconForAchievement` - -
- `UserService/UserEmailPasswordAuthorize4` - accessToken, checksum, deviceKey, email, isWeb, languageKey, password
- `UserService/UserFacebookAuthorize` - -
- `UserService/UserGameCenterAuthorize` - -
- `UserService/UserGooglePlayAuthorize` - -
- `UserService/UserKeyPasswordAuthorize` - -
- `UserService/UserNowGGAuthorize` - -
- `UserService/VIPBoost` - -
- `UserService/VerifyEmail` - accessToken, checksum
- `UserService/VerifyEmailVerificationCode` - -

### Templated method paths

The method name is a runtime argument in these templates:

- `/BattleService/{0}?battleId={1}&clientOutcomeType={2}&clientEndFrame={3}&clientResultString={4}&attackingShipHp={5}&checksum={6}&clientVersion={7}&accessToken={8}`
- `/BattleService/{0}?battleId={1}&itemDesignId={2}&clientDateTime={3}&checksum={4}&accessToken={5}`
- `/BattleService/{0}?clientHp={1}&clientDateTime={2}&checksum={3}&accessToken={4}&itemDesignId={5}`
- `/BattleService/{0}?take={1}&skip={2}&accessToken={3}&clientDateTime={4}`
- `/MissionService/{0}?battleId={1}&missionEventId={2}&clientDateTime={3}&clientNumber={4}&checksum={5}&accessToken={6}`
- `/MissionService/{0}?missionDesignId={1}&messageId={2}&clientDateTime={3}&checksum={4}&accessToken={5}`
- `/MissionService/{0}?missionDesignId={1}&missionEventId={2}&messageId={3}&clientDateTime={4}&clientNumber={5}&checksum={6}&accessToken={7}`
- `/UserService/{0}?userId={1}&accessToken={2}`

### Versioned method names

Carried as bare method names, for the call form that passes service and method separately:

`AcceptBattle4`, `AcceptBattle5`, `CreateAndAcceptBattle3`, `CreateAndAcceptBattle4`, `CreateBattle8`, `CreateBattle9`, `CreateBattleFromMarker2`, `CreateChallengeBattle2`, `CreateFriendlyBattle5`, `CreateFriendlyBattle6`, `CreateMission2`, `CreateMission3`, `CreateRaidBattle4`, `CreateRaidBattle6`, `DeviceLogin16`, `DeviceLogin17`, `FinaliseBattle14`, `FinaliseBattle15`, `GetBattle2`, `GetBattle3`, `GetLiveAIBattle2`, `GetUnsyncBattle2`, `ListAllUserDataFirst2`, `ListMissionBattles2`, `ListPvPAndLLPvPBattles2`, `RevengeBattle6`, `RevengeBattle7`, `RevengeBattleById2`, `RunVoid0`, `RunVoidRef2`, `Select1`, `SelectEvent3`, `SelectEvent4`, `SelectInstantMission3`, `SelectInstantMission4`, `SpeedUpShipHp2`, `UploadDataL2`

## API hosts

The client holds scheme-less host fragments and picks one at runtime; the scheme and the
field-to-host mapping are not recoverable from the literal table alone.

| Host | Role | Probe on 2026-12-15 |
| --- | --- | --- |
| `api.pixelstarships.com` | Prod (primary API) | DNS OK (18.238.49.x). `POST /UserService/HeartBeat4` -> 200 `<HeartBeat errorMessage="An error occurred." />` |
| `api2.pixelstarships.com` | Prod2 / api2 API host | DNS OK (18.238.49.x). Same POST reply. `GET` -> 405, unknown method -> 404 |
| `apiraw.pixelstarships.com` | ProdRaw API host | DNS OK (52.21.59.133, 32.201.142.178). Same POST reply |
| `apibackup.pixelstarships.com` | Backup API host | DNS OK (18.238.49.x). HTTPS GET timed out after 10 s |
| `apidev.pixelstarships.com` | Dev API host | DNS OK (18.238.49.x) |
| `apistaging.pixelstarships.com` | Staging API host | DNS OK (18.238.49.x) |
| `apitest.pixelstarships.com` | Test API host | DNS OK (18.238.49.x) |
| `api.pixship.anjy.net` | China/Xin API host (CNAME -> Alibaba Kunlun CDN, offline.specialcdnstatus.com = parked) | CNAME to an Alibaba Kunlun CDN host parked on `offline.specialcdnstatus.com` |
| `apidev.pixship.anjy.net` | ChinaDev API host (47.106.68.195, Alibaba Cloud CN) | 47.106.68.195 (Alibaba Cloud CN); the only `.anjy.net` host that still resolves |
| `mobileapi.pixship.anjy.net` | TapTap/China mobile API host (CDN-parked) | CNAME to an Alibaba Kunlun CDN host parked on `offline.specialcdnstatus.com` |
| `assets.pixelstarships.com` | Asset CDN (pss1.b-cdn.net / 169.150.236.97) | `pss1.b-cdn.net`, 169.150.236.97 (BunnyCDN) |
| `cf.pixelstarships.com` | CloudFront CDN (13.33.67.x) | 13.33.67.x (CloudFront) |
| `dokfcbc7esdbx.cloudfront.net` | CloudFront asset host | CloudFront asset host |
| `res.pixship.anjy.net` | China resource CDN (CDN-parked) | CNAME to an Alibaba Kunlun CDN host parked on `offline.specialcdnstatus.com` |
| `pixelstarships.s3.amazonaws.com` | Legacy S3 asset bucket | legacy asset bucket |

The client selects the host from `PixelStarships.Configuration` fields (`ProdURL`, `Prod1URL`,
`Prod2URL`, `ProdRawURL`, `DevURL`, `StagingURL`, `TestURL`, `BackupURL`, `ChinaURL`,
`ChinaDevURL`, `XinURL`, `TapTapURL`) under `ServerEnum`, with `get_DefaultServerUrl`,
`get_FallbackServerUrl`, `get_FallbackSSLServerURL`, `GetServerUrlFromName`, `ChangeServer` and
`UpgradeToHttps`. Which field holds which host is not recoverable from the literal table.

## Realtime

- WebSocket path `/heartbeatSocket?accessToken=`, on the selected server host.
- REST fallback `/UserService/HeartBeat4?clientDateTime=`.
- Push rides Pusher (`pusherapp.com`); the client calls `/UserService/PusherAuth?accessToken=`.

## Third-party hosts

`172.20.10.4`, `access.line.me`, `accounts.google.com`, `admin.pixship.anjy.net`, `admindev.pixship.anjy.net`, `api.line.me`, `api.nexus-dev.gg`, `api.nexus.gg`, `api.twitter.com`, `auth`, `collect.analytics.unity3d.com`, `config.services.api.unity.com`, `connect.facebook.net`, `details`, `developers.facebook.com`, `discord.com`, `docs.unity3d.com`, `file`, `github.com`, `graph.facebook.com`, `graph.{0}`, `http`, `https`, `iap`, `iap-stg.services.api.unity.com`, `iap.services.api.unity.com`, `insights-staging.unity3d.com`, `insights.unity3d.com`, `itunes.apple.com`, `james.newtonking.com`, `localhost`, `localhost:{0}`, `microsoft.com`, `mobileadmin.pixelstarships.com`, `mocktarget.url`, `msdn.microsoft.com`, `news`, `oauth2.googleapis.com`, `picsum.photos`, `pixelstarships.com`, `pixelstarships.fandom.com`, `pixelstarships.s3.amazonaws.com`, `pixelstarships.wikia.com`, `play.google.com`, `player-account.unity.com`, `player-auth-stg.services.api.unity.com`, `player-auth.services.api.unity.com`, `player-login.unity.com`, `prd.insights.analytics.unity3d.com`, `project-id.live-content.unity3dusercontent.com`, `ps.gamesun.cn`, `schemas.datacontract.org`, `schemas.microsoft.com`, `schemas.xmlsoap.org`, `seasonpass`, `services.api.unity.com`, `social-stg.services.api.unity.com`, `social.services.api.unity.com`, `someone.is.screwing.with.the.headers.com`, `srdebugger.stompyrobot.uk`, `staging.services.api.unity.com`, `subscription`, `testing.url`, `twitter.com`, `u@`, `unity.com`, `unity3d.com`, `webshop-stg.services.api.unity.com`, `webshop.services.api.unity.com`, `ws`, `wss`, `www.facebook.com`, `www.gstatic.com`, `www.instagram.com`, `www.pixelstarships.com`, `www.reddit.com`, `www.w3.org`, `wwwbackup.pixelstarships.com`, `wwwdev.pixelstarships.com`, `wwwstaging.pixelstarships.com`, `x.la`

## Limits

- Client-side only. The server may expose endpoints the client does not carry, and may have
  retired ones the client still names.
- No game version is recorded: the app bundle reports its own version, not the game's.
- The literal table records templates, so a parameter's presence is evidence that the client
  sends that parameter, not that the server requires it.
- No native decompile was done (no Ghidra, Hopper or Kuna on the analysis host), so field
  values and the host-selection branch remain unresolved.
- The app is sandboxed, so PlayerPrefs overrides and the Unity `Player.log` were not readable.
