package main

import (
	"context"
	"errors"
	"reflect"
	"testing"
	"time"

	"go.mau.fi/mautrix-meta/pkg/messagix"
	"go.mau.fi/mautrix-meta/pkg/messagix/socket"
	"go.mau.fi/mautrix-meta/pkg/messagix/table"
)

var _ func(*app, context.Context, *messagix.Client) = (*app).backfill

type backfillRangeWait struct {
	syncGroup  int64
	generation uint64
}

type backfillTestClient struct {
	keyStores   map[int64]*socket.KeyStoreData
	generations map[int64]uint64
	fetchCounts map[int64]int

	initialCalls []int64
	fetchCalls   []int64
	rangeWaits   []backfillRangeWait

	onWaitInitial func(context.Context, int64) error
	onFetch       func(context.Context, int64, int) (*table.LSTable, error)
	onWaitRange   func(context.Context, int64, uint64) error
}

func (f *backfillTestClient) WaitForInitialThreadRange(ctx context.Context, syncGroup int64) error {
	f.initialCalls = append(f.initialCalls, syncGroup)
	if f.onWaitInitial != nil {
		return f.onWaitInitial(ctx, syncGroup)
	}
	return nil
}

func (f *backfillTestClient) GetSyncGroupKeyStore(syncGroup int64) *socket.KeyStoreData {
	keyStore := f.keyStores[syncGroup]
	if keyStore == nil {
		return nil
	}
	copied := *keyStore
	return &copied
}

func (f *backfillTestClient) ThreadRangeGeneration(syncGroup int64) uint64 {
	return f.generations[syncGroup]
}

func (f *backfillTestClient) FetchMoreThreads(
	ctx context.Context,
	syncGroup int64,
) (*socket.KeyStoreData, *table.LSTable, error) {
	f.fetchCalls = append(f.fetchCalls, syncGroup)
	if f.fetchCounts == nil {
		f.fetchCounts = make(map[int64]int)
	}
	f.fetchCounts[syncGroup]++
	if f.onFetch != nil {
		tbl, err := f.onFetch(ctx, syncGroup, f.fetchCounts[syncGroup])
		return nil, tbl, err
	}
	return nil, nil, nil
}

func (f *backfillTestClient) WaitForThreadRange(ctx context.Context, syncGroup int64, generation uint64) error {
	f.rangeWaits = append(f.rangeWaits, backfillRangeWait{syncGroup: syncGroup, generation: generation})
	if f.onWaitRange != nil {
		return f.onWaitRange(ctx, syncGroup, generation)
	}
	if f.generations[syncGroup] <= generation {
		return errors.New("thread range generation did not advance")
	}
	return nil
}

func (f *backfillTestClient) advance(syncGroup, minThreadKey int64, hasMore bool) {
	if f.generations == nil {
		f.generations = make(map[int64]uint64)
	}
	if f.keyStores == nil {
		f.keyStores = make(map[int64]*socket.KeyStoreData)
	}
	f.generations[syncGroup]++
	f.keyStores[syncGroup] = &socket.KeyStoreData{MinThreadKey: minThreadKey, HasMoreBefore: hasMore}
}

func newBackfillTestApp(t *testing.T) *app {
	t.Helper()
	a := newApp()
	t.Cleanup(a.cancel)
	a.cache.setSelfID(1)
	return a
}

func TestLightSpeedBackfillFetchesEncryptedThenRegularAndIngests(t *testing.T) {
	a := newBackfillTestApp(t)
	client := &backfillTestClient{
		keyStores: map[int64]*socket.KeyStoreData{
			95: {MinThreadKey: 100, HasMoreBefore: true},
			1:  {MinThreadKey: 200, HasMoreBefore: true},
		},
		generations: make(map[int64]uint64),
	}
	client.onFetch = func(_ context.Context, syncGroup int64, _ int) (*table.LSTable, error) {
		switch syncGroup {
		case 95:
			client.advance(95, 90, false)
			return &table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
				ThreadKey: 9501, ThreadName: "Encrypted", ThreadType: table.TINCAN_GROUP_DISAPPEARING, FolderName: "inbox",
			}}}, nil
		case 1:
			client.advance(1, 190, false)
			return &table.LSTable{LSDeleteThenInsertThread: []*table.LSDeleteThenInsertThread{{
				ThreadKey: 101, ThreadName: "Regular", ThreadType: table.GROUP_THREAD, FolderName: "inbox",
			}}}, nil
		default:
			return nil, errors.New("unexpected sync group")
		}
	}

	if err := a.runLightSpeedBackfill(context.Background(), client, 4, time.Second); err != nil {
		t.Fatalf("backfill returned error: %v", err)
	}
	if want := []int64{95, 1}; !reflect.DeepEqual(client.initialCalls, want) || !reflect.DeepEqual(client.fetchCalls, want) {
		t.Fatalf("initial calls %v and fetch calls %v, want %v", client.initialCalls, client.fetchCalls, want)
	}
	if len(client.rangeWaits) != 2 || client.rangeWaits[0].syncGroup != 95 || client.rangeWaits[1].syncGroup != 1 {
		t.Fatalf("unexpected range waits: %#v", client.rangeWaits)
	}
	if thread, ok := a.cache.thread(9501); !ok || !thread.encrypted {
		t.Fatalf("encrypted backfill table was not ingested: %#v, %t", thread, ok)
	}
	if thread, ok := a.cache.thread(101); !ok || thread.encrypted {
		t.Fatalf("regular backfill table was not ingested: %#v, %t", thread, ok)
	}
}

func TestLightSpeedBackfillCapsPagesPerGroup(t *testing.T) {
	a := newBackfillTestApp(t)
	client := &backfillTestClient{
		keyStores: map[int64]*socket.KeyStoreData{
			95: {MinThreadKey: 1000, HasMoreBefore: true},
			1:  {MinThreadKey: 1000, HasMoreBefore: true},
		},
		generations: make(map[int64]uint64),
	}
	client.onFetch = func(_ context.Context, syncGroup int64, _ int) (*table.LSTable, error) {
		client.advance(syncGroup, client.keyStores[syncGroup].MinThreadKey-1, true)
		return &table.LSTable{}, nil
	}

	if err := a.runLightSpeedBackfill(context.Background(), client, 4, time.Second); err != nil {
		t.Fatalf("backfill returned error: %v", err)
	}
	want := []int64{95, 95, 95, 95, 1, 1, 1, 1}
	if !reflect.DeepEqual(client.fetchCalls, want) {
		t.Fatalf("fetch calls = %v, want %v", client.fetchCalls, want)
	}
	if len(client.rangeWaits) != len(want) {
		t.Fatalf("got %d range waits, want %d", len(client.rangeWaits), len(want))
	}
}

func TestLightSpeedBackfillStopsWhenThreadKeyDoesNotAdvance(t *testing.T) {
	a := newBackfillTestApp(t)
	client := &backfillTestClient{
		keyStores: map[int64]*socket.KeyStoreData{
			95: {MinThreadKey: 50, HasMoreBefore: true},
			1:  {MinThreadKey: 50, HasMoreBefore: false},
		},
		generations: make(map[int64]uint64),
	}
	client.onFetch = func(_ context.Context, syncGroup int64, _ int) (*table.LSTable, error) {
		client.advance(syncGroup, 50, true)
		return &table.LSTable{}, nil
	}

	if err := a.runLightSpeedBackfill(context.Background(), client, 4, time.Second); err != nil {
		t.Fatalf("backfill returned error: %v", err)
	}
	if want := []int64{95}; !reflect.DeepEqual(client.fetchCalls, want) {
		t.Fatalf("fetch calls = %v, want %v", client.fetchCalls, want)
	}
}

func TestLightSpeedBackfillGroupFailureDoesNotBlockNextGroup(t *testing.T) {
	a := newBackfillTestApp(t)
	encryptedErr := errors.New("encrypted range unavailable")
	client := &backfillTestClient{
		keyStores: map[int64]*socket.KeyStoreData{1: {HasMoreBefore: false}},
	}
	client.onWaitInitial = func(_ context.Context, syncGroup int64) error {
		if syncGroup == 95 {
			return encryptedErr
		}
		return nil
	}

	err := a.runLightSpeedBackfill(context.Background(), client, 4, time.Second)
	if !errors.Is(err, encryptedErr) {
		t.Fatalf("backfill error = %v, want encrypted error", err)
	}
	if want := []int64{95, 1}; !reflect.DeepEqual(client.initialCalls, want) {
		t.Fatalf("initial calls = %v, want %v", client.initialCalls, want)
	}
}

func TestLightSpeedBackfillGroupTimeoutDoesNotBlockNextGroup(t *testing.T) {
	a := newBackfillTestApp(t)
	client := &backfillTestClient{
		keyStores: map[int64]*socket.KeyStoreData{1: {HasMoreBefore: false}},
	}
	client.onWaitInitial = func(ctx context.Context, syncGroup int64) error {
		if syncGroup == 95 {
			<-ctx.Done()
			return ctx.Err()
		}
		return nil
	}

	err := a.runLightSpeedBackfill(context.Background(), client, 4, 20*time.Millisecond)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("backfill error = %v, want deadline exceeded", err)
	}
	if want := []int64{95, 1}; !reflect.DeepEqual(client.initialCalls, want) {
		t.Fatalf("initial calls = %v, want %v", client.initialCalls, want)
	}
}

func TestLightSpeedBackfillHonorsSessionCancellation(t *testing.T) {
	a := newBackfillTestApp(t)
	client := &backfillTestClient{
		keyStores:   map[int64]*socket.KeyStoreData{95: {MinThreadKey: 50, HasMoreBefore: true}},
		generations: make(map[int64]uint64),
	}
	fetched := make(chan struct{})
	client.onFetch = func(_ context.Context, _ int64, _ int) (*table.LSTable, error) {
		close(fetched)
		return &table.LSTable{}, nil
	}
	client.onWaitRange = func(ctx context.Context, _ int64, _ uint64) error {
		<-ctx.Done()
		return ctx.Err()
	}
	ctx, cancel := context.WithCancel(context.Background())
	result := make(chan error, 1)
	go func() {
		result <- a.runLightSpeedBackfill(ctx, client, 4, 5*time.Second)
	}()

	<-fetched
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("backfill error = %v, want context canceled", err)
		}
	case <-time.After(time.Second):
		t.Fatal("backfill did not stop after session cancellation")
	}
	if want := []int64{95}; !reflect.DeepEqual(client.initialCalls, want) {
		t.Fatalf("initial calls = %v, want %v", client.initialCalls, want)
	}
}

func TestBackfillAcceptsNilClient(t *testing.T) {
	a := newBackfillTestApp(t)
	a.backfill(context.Background(), nil)
}
