import dev.robocode.tankroyale.runner.BattleResults;
import dev.robocode.tankroyale.runner.BattleRunner;
import dev.robocode.tankroyale.runner.BattleSetup;
import dev.robocode.tankroyale.runner.BotEntry;

import java.nio.file.Path;
import java.util.List;
import java.util.function.Consumer;

/** Runs submitted source against a trusted reference through the real embedded server. */
public final class BattleSmoke {
    public static void main(String[] args) {
        boolean team = args.length == 5 && args[4].equals("twinduel");
        if (args.length != 4 && !team) {
            throw new IllegalArgumentException("Expected submitted path, reference path, name, version and optional twinduel");
        }
        Consumer<BattleSetup.Builder> configure = builder -> {
            builder.setNumberOfRounds(1);
            builder.setReadyTimeoutMicros(10_000_000);
        };
        var setup = team ? BattleSetup.twinDuel(configure) : BattleSetup.oneVsOne(configure);
        BattleResults results;
        try (BattleRunner runner = BattleRunner.create(builder -> builder.embeddedServer())) {
            results = runner.runBattle(setup, List.of(
                    BotEntry.of(Path.of(args[0])), BotEntry.of(Path.of(args[1]))));
        }
        if (results.getNumberOfRounds() != 1 || results.getResults().size() != 2 ||
                results.getResults().stream().anyMatch(result -> result.isTeam() != team) ||
                results.getResults().stream().noneMatch(result ->
                        result.getName().equals(args[2]) && result.getVersion().equals(args[3]))) {
            throw new IllegalStateException("The submitted entry did not complete one full round");
        }
        System.out.println("RUMBLE_BATTLE_READY " + args[2] + " " + args[3]);
    }
}
