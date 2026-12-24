package main

import (
	"context"
	"errors"
	"fmt"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

const (
	backfillMaxPagesPerGroup = 4
	backfillGroupTimeout     = 45 * time.Second
)

var backfillSyncGroups = [...]int64{95, 1}

type threadBackfillClient interface {
	WaitForInitialThreadRange(ctx context.Context, syncGroup int64) error
	GetSyncGroupKeyStore(syncGroup int64) *socket.KeyStoreData
	ThreadRangeGeneration(syncGroup int64) uint64
	FetchMoreThreads(ctx context.Context, syncGroup int64) (*socket.KeyStoreData, *table.LSTable, error)
	WaitForThreadRange(ctx context.Context, syncGroup int64, generation uint64) error
}

// backfill is intended to run in a goroutine with the session context after start succeeds.
func (a *app) backfill(ctx context.Context, client *messagix.Client) {
	if client == nil {
		return
	}
	if err := a.runLightSpeedBackfill(ctx, client, backfillMaxPagesPerGroup, backfillGroupTimeout); err != nil {
		a.noteAuthRejected(err)
		if ctx.Err() == nil {
			client.GetLogger().Warn().Err(err).Msg("LightSpeed thread backfill finished with errors")
		}
	}
}

func (a *app) runLightSpeedBackfill(
	ctx context.Context,
	client threadBackfillClient,
	maxPagesPerGroup int,
	groupTimeout time.Duration,
) error {
	var errs []error
	for _, syncGroup := range backfillSyncGroups {
		if err := ctx.Err(); err != nil {
			return errors.Join(append(errs, err)...)
		}
		groupCtx, cancel := context.WithTimeout(ctx, groupTimeout)
		err := a.backfillLightSpeedGroup(groupCtx, client, syncGroup, maxPagesPerGroup)
		cancel()
		if err == nil {
			continue
		}
		errs = append(errs, err)
		if ctx.Err() != nil {
			return errors.Join(errs...)
		}
	}
	return errors.Join(errs...)
}

func (a *app) backfillLightSpeedGroup(
	ctx context.Context,
	client threadBackfillClient,
	syncGroup int64,
	maxPages int,
) error {
	if maxPages <= 0 {
		return nil
	}
	if err := client.WaitForInitialThreadRange(ctx, syncGroup); err != nil {
		return fmt.Errorf("wait for initial thread range in sync group %d: %w", syncGroup, err)
	}

	for page := 0; page < maxPages; page++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		keyStore := client.GetSyncGroupKeyStore(syncGroup)
		if keyStore == nil || !keyStore.HasMoreBefore {
			return nil
		}
		previousMinThreadKey := keyStore.MinThreadKey
		generation := client.ThreadRangeGeneration(syncGroup)
		_, tbl, err := client.FetchMoreThreads(ctx, syncGroup)
		if err != nil {
			return fmt.Errorf("fetch more threads in sync group %d: %w", syncGroup, err)
		}
		if tbl == nil {
			return nil
		}

		// FetchMoreThreads already calls PostHandlePublishResponse; only ingest the table here.
		a.cache.ingest(tbl)
		if err := client.WaitForThreadRange(ctx, syncGroup, generation); err != nil {
			return fmt.Errorf("wait for thread range in sync group %d: %w", syncGroup, err)
		}

		keyStore = client.GetSyncGroupKeyStore(syncGroup)
		if keyStore == nil || !keyStore.HasMoreBefore || keyStore.MinThreadKey == previousMinThreadKey {
			return nil
		}
	}
	return nil
}
